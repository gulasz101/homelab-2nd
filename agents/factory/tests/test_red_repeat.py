#!/usr/bin/env python3
"""GUL-2930: the red gate runs every AC check more than once.

One flaky FAIL used to pass red. A check that fails on its first run and passes
on the next proves nothing about the tree, so `check-red` must run each unique
check `--repeats` times (default 2) and only pass red when every run reported
FAIL. The engine passes `redRepeats` from engine.json, default 2, and ENGINE.md
and engine.json document it.

Cases (one class per AC, driven by agents/factory/tests/red-repeat-check.sh):

    AC-1  RedFlaky         a FAIL-then-PASS check does not pass red, the reason
                           names the run and says flaky, and the check ran twice
    AC-2  RedRepeats       an always-FAIL check passes red after exactly
                           --repeats runs, default 2
    AC-3  EngineRepeats    judge_red passes redRepeats from engine.json (default 2)
                           to check-red, and load_config keeps the key
    AC-4  RedRepeatDocs    ENGINE.md and engine.json document redRepeats

Everything runs against throw-away git repos under TMPDIR and reads nothing
outside this repository: no $HOME, no host path, so the Air and CI agree.
Standard library only, python3 -I.

    python3 agents/factory/tests/test_red_repeat.py RedFlaky   (one class)
"""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

# GUL-2080: an inherited GIT_DIR made fixture repos write into the real checkout.
for _var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
             "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
             "GIT_NAMESPACE", "GIT_PREFIX", "GIT_CONFIG", "GIT_CONFIG_GLOBAL"):
    os.environ.pop(_var, None)

HERE = os.path.dirname(os.path.abspath(__file__))
FACTORY = os.path.abspath(os.path.join(HERE, "..", "factory.py"))
ENGINE = os.path.abspath(os.path.join(HERE, "..", "engine.py"))
ENGINE_JSON = os.path.abspath(os.path.join(HERE, "..", "engine.json"))
ENGINE_MD = os.path.abspath(os.path.join(HERE, "..", "ENGINE.md"))
REPO_NAME = "gulasz101/homelab-2nd"

GIT_ENV = {"GIT_AUTHOR_NAME": "red repeat test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
           "GIT_COMMITTER_NAME": "red repeat test", "GIT_COMMITTER_EMAIL": "test@example.invalid"}
# GUL-2613: `-c user.*` also satisfies a launcher that forces user.useConfigOnly.
GIT_IDENT = ("-c", "user.name=red repeat test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false")

# Both fixture checks count their runs in $REPEAT_STATE, a file OUTSIDE the
# fixture repo so it never shows up in check-red's diff.
FLAKY_SCRIPT = """#!/usr/bin/env bash
set -u
n=$(( $(cat "$REPEAT_STATE" 2>/dev/null || echo 0) + 1 ))
printf '%s\\n' "$n" > "$REPEAT_STATE"
if [ "$n" -ge 2 ]; then
  echo "@AC@: PASS"
  exit 0
fi
echo "@AC@: FAIL the bug is still on this tree"
exit 1
"""

ALWAYS_FAIL_SCRIPT = """#!/usr/bin/env bash
set -u
n=$(( $(cat "$REPEAT_STATE" 2>/dev/null || echo 0) + 1 ))
printf '%s\\n' "$n" > "$REPEAT_STATE"
echo "@AC@: FAIL the fix is not written yet"
exit 1
"""


def write_text(path, text, mode=0o644):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(path, mode)


def git(cwd, *args):
    proc = subprocess.run(["git"] + list(GIT_IDENT) + list(args), cwd=cwd,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          env=dict(os.environ, **GIT_ENV))
    if proc.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (" ".join(args), proc.stderr.strip()[:300]))
    return proc.stdout.strip()


def base_repo(tmp):
    """A one-commit git repo: the base tree check-red diffs against."""
    repo = os.path.join(tmp, "repo")
    os.makedirs(repo)
    git(repo, "init", "-q", "-b", "main")
    write_text(os.path.join(repo, "README.md"), "base tree\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-q", "-m", "base")
    return repo, git(repo, "rev-parse", "HEAD")


def fixture(tmp, ac_id, script):
    """A repo whose red diff adds one test check and its spec: both test paths."""
    repo, base = base_repo(tmp)
    os.makedirs(os.path.join(repo, "tests"))
    write_text(os.path.join(repo, "tests", "ac.sh"), script.replace("@AC@", ac_id), 0o755)
    spec = {"repo": REPO_NAME, "base": "main", "kind": "tests",
            "allowedPaths": ["tests/**"],
            "acs": [{"id": ac_id, "text": "the red gate repeats its AC checks",
                     "check": "bash tests/ac.sh"}],
            "maxDiffLines": 100}
    # load_spec reads the one fenced ```json block of a markdown document.
    body = ("# Red repeat fixture\n\n```json\n" + json.dumps(spec, indent=1)
            + "\n```\n")
    spec_path = os.path.join(repo, "tests", "spec.md")
    write_text(spec_path, body)
    return repo, base, spec_path


def run_check_red(repo, base, spec_path, extra=(), env_extra=None):
    cmd = [sys.executable, "-I", FACTORY, "check-red",
           "--repo", repo, "--base", base, "--spec", spec_path] + list(extra)
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          env=dict(os.environ, **(env_extra or {})))
    parsed = None
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    if lines:
        try:
            parsed = json.loads(lines[-1])
        except ValueError:
            parsed = None
    tail = " ".join((proc.stderr or proc.stdout or "").split())[-300:]
    return proc, parsed, tail


def run_count(state_path):
    try:
        with open(state_path, "r", encoding="utf-8") as fh:
            return int(fh.read().strip() or 0)
    except (OSError, ValueError):
        return 0


def names_the_run(reason):
    """The reason names the run that passed: `run 2 of 2`, `repeat 2`, `second run`,
    `2 runs`."""
    low = reason.lower()
    if re.search(r"(second|2nd)\s+run", low):
        return True
    if re.search(r"(run|repeat)[^0-9]{0,15}\b2\b", low):
        return True
    return re.search(r"\b2\b[^0-9]{0,15}(run|repeat)", low) is not None


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="red-repeat-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class RedFlaky(Case):
    """AC-1: a check that FAILs once and then PASSes does not pass red."""

    def test_flaky_check_cannot_pass_red(self):
        repo, base, spec_path = fixture(self.tmp, "AC-1", FLAKY_SCRIPT)
        state = os.path.join(self.tmp, "runs")
        proc, parsed, tail = run_check_red(repo, base, spec_path, ["--repeats", "2"],
                                           {"REPEAT_STATE": state})
        self.assertEqual(
            proc.returncode, 1,
            "check-red exited %d, want 1: a FAIL-then-PASS check must fail red, "
            "not pass it or error out: %s" % (proc.returncode, tail))
        self.assertIsNotNone(parsed, "check-red printed no JSON line: %s" % tail)
        self.assertIs(parsed.get("ok"), False,
                      "check-red said ok=true for a flaky check: %s" % json.dumps(parsed))
        reason = " ".join(str(r) for r in parsed.get("reasons") or [])
        self.assertIn("flaky", reason.lower(),
                      "the red reason does not say flaky: %r" % reason)
        self.assertTrue(names_the_run(reason),
                        "the red reason does not name the run that passed: %r" % reason)
        runs = run_count(state)
        self.assertEqual(runs, 2,
                         "the check ran %d time(s), want exactly 2 for --repeats 2" % runs)


class RedRepeats(Case):
    """AC-2: an always-FAIL check passes red after exactly --repeats runs, default 2."""

    def test_default_runs_the_check_twice(self):
        repo, base, spec_path = fixture(self.tmp, "AC-2", ALWAYS_FAIL_SCRIPT)
        state = os.path.join(self.tmp, "runs")
        proc, parsed, tail = run_check_red(repo, base, spec_path,
                                           env_extra={"REPEAT_STATE": state})
        self.assertEqual(proc.returncode, 0,
                         "check-red exited %d with no --repeats, want 0 (an always-FAIL "
                         "check must pass red): %s" % (proc.returncode, tail))
        self.assertIsNotNone(parsed, "check-red printed no JSON line: %s" % tail)
        self.assertIs(parsed.get("ok"), True,
                      "check-red did not pass red: %s" % json.dumps(parsed))
        runs = run_count(state)
        self.assertEqual(runs, 2,
                         "the check ran %d time(s) without --repeats, want 2 (default)" % runs)

    def test_repeats_flag_runs_that_many_times(self):
        repo, base, spec_path = fixture(self.tmp, "AC-2", ALWAYS_FAIL_SCRIPT)
        state = os.path.join(self.tmp, "runs")
        proc, parsed, tail = run_check_red(repo, base, spec_path, ["--repeats", "3"],
                                           {"REPEAT_STATE": state})
        self.assertEqual(proc.returncode, 0,
                         "check-red exited %d with --repeats 3, want 0: %s"
                         % (proc.returncode, tail))
        self.assertIsNotNone(parsed, "check-red printed no JSON line: %s" % tail)
        runs = run_count(state)
        self.assertEqual(runs, 3,
                         "the check ran %d time(s) with --repeats 3, want exactly 3" % runs)


class EngineRepeats(Case):
    """AC-3: the engine passes redRepeats from engine.json (default 2) to check-red."""

    def engine_module(self):
        spec = importlib.util.spec_from_file_location("factory_engine_gul2930", ENGINE)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def check_red_argv(self, cfg):
        """judge_red's factory.py argv, captured instead of run."""
        mod = self.engine_module()
        calls = []
        original = mod.run_factory

        def fake(args):
            calls.append(list(args))
            parsed = {"ok": True, "check": args[0], "reasons": []}
            if args[0] == "commit":
                parsed["sha"] = "f" * 40
            return mod.CheckResult(list(args), 0, parsed, "")

        mod.run_factory = fake
        try:
            engine = mod.Engine(cfg, api=object(), apply=True)
            engine.passed = lambda *a, **k: None
            engine.enter = lambda *a, **k: None
            st = {"workOrder": "GUL-1",
                  "workOrderId": "00000000-0000-4000-8000-000000000001",
                  "repo": REPO_NAME, "base": "main", "baseSha": "a" * 40,
                  "worktree": self.tmp,
                  "specFile": os.path.join(self.tmp, "spec.md")}
            row = {"identifier": "GUL-2", "stage": "red",
                   "issueId": "00000000-0000-4000-8000-000000000002"}
            engine.judge_red(st, row)
        finally:
            mod.run_factory = original
        for call in calls:
            if call and call[0] == "check-red":
                return call
        raise AssertionError("judge_red never ran factory.py check-red: %r" % (calls,))

    @staticmethod
    def repeats_value(argv):
        for i, arg in enumerate(argv):
            if arg == "--repeats" and i + 1 < len(argv):
                try:
                    return int(argv[i + 1])
                except ValueError:
                    return None
            if arg.startswith("--repeats="):
                try:
                    return int(arg.split("=", 1)[1])
                except ValueError:
                    return None
        return None

    def cfg(self, **extra):
        cfg = {"repos": {REPO_NAME: {"clone": self.tmp, "worktrees": self.tmp,
                                     "projectId": "p0000000-0000-4000-8000-000000000001"}}}
        cfg.update(extra)
        return cfg

    def test_engine_passes_configured_red_repeats(self):
        argv = self.check_red_argv(self.cfg(redRepeats=3))
        got = self.repeats_value(argv)
        self.assertEqual(got, 3,
                         "check-red argv %r does not pass --repeats 3 from engine.json" % (argv,))

    def test_engine_defaults_to_two_repeats(self):
        argv = self.check_red_argv(self.cfg())
        got = self.repeats_value(argv)
        effective = 2 if got is None else got
        self.assertEqual(effective, 2,
                         "check-red argv %r does not use the default --repeats 2" % (argv,))

    def test_load_config_keeps_red_repeats(self):
        path = os.path.join(self.tmp, "engine.json")
        write_text(path, json.dumps({"redRepeats": 4}))
        mod = self.engine_module()
        old = os.environ.get("FACTORY_ENGINE_CONFIG")
        os.environ["FACTORY_ENGINE_CONFIG"] = path
        try:
            cfg = mod.load_config()
        finally:
            if old is None:
                os.environ.pop("FACTORY_ENGINE_CONFIG", None)
            else:
                os.environ["FACTORY_ENGINE_CONFIG"] = old
        self.assertEqual(cfg.get("redRepeats"), 4,
                         "load_config drops redRepeats from engine.json (keys: %r)"
                         % (sorted(cfg),))


class RedRepeatDocs(Case):
    """AC-4: ENGINE.md and engine.json document redRepeats."""

    def test_engine_json_declares_red_repeats(self):
        try:
            with open(ENGINE_JSON, "r", encoding="utf-8") as fh:
                cfg = json.load(fh)
        except (OSError, ValueError) as exc:
            self.fail("engine.json is unreadable: %s" % exc)
        self.assertIn("redRepeats", cfg,
                      "engine.json has no redRepeats key (keys: %r)" % (sorted(cfg),))
        value = cfg["redRepeats"]
        self.assertIsInstance(value, int,
                              "engine.json redRepeats is not an integer: %r" % (value,))
        self.assertGreaterEqual(value, 1,
                                "engine.json redRepeats must be at least 1: %r" % (value,))

    def test_engine_md_documents_red_repeats(self):
        try:
            with open(ENGINE_MD, "r", encoding="utf-8") as fh:
                text = fh.read()
        except OSError as exc:
            self.fail("ENGINE.md is unreadable: %s" % exc)
        self.assertIn("redRepeats", text,
                      "ENGINE.md never names the redRepeats engine setting")
        self.assertIn("--repeats", text,
                      "ENGINE.md never names the check-red --repeats flag")


if __name__ == "__main__":
    unittest.main()
