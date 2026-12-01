# Factory work-order contract (GUL-436, ADR-093)

This file is the law for `agents/factory/factory.py`. A script, not a model,
decides whether a factory stage passed. Everything the script reads and prints
is defined here. If code and this file disagree, the code is wrong.

Design rules:

- Python 3 standard library only, run as `python3 -I agents/factory/factory.py <subcommand>`.
  JSON, not YAML: the system `python3` on the Air and in CI has no PyYAML.
- **The script runs from a checkout of `main`, never from the work order's checkout**
  (GUL-502, ADR-096). `agents/factory/factory-run.sh` — installed as
  `~/.local/bin/factory` and `/Users/paperclip/factory/bin/factory` — force-moves the
  tooling checkout `/Users/paperclip/factory/tooling` to `refs/remotes/origin/main` on
  every call and executes the copy there, so every subcommand is the code on
  `main`: a check fixed and merged today decides today, and no stage ever passes
  on a client frozen at the spec's `baseSha`. The work order's own checkout still
  runs the checks, because every check diffs its working tree and the commits on
  its branch — it is data to the script, not the script. A refresh that fails (no
  network, dirty tooling copy) is a setup error, exit 2: running a stale copy
  silently is exactly the bug the wrapper removes. A work order whose `cwd` is
  the tooling checkout is refused, because a branch cut there would be moved off
  it by the next call.
- `git` is called through `subprocess` with an argument list, never through a
  shell string. The one deliberate exception: AC `check` commands (point 2),
  which are defined as shell commands and run with `bash -c` from the repo
  root — a work order is human-approved text, and the spec author is on the
  hook for its checks.
- No stage check talks to Paperclip. Network use in `lint-spec`/`check-*`/
  `commit`/`open-pr` is only `gh`, only inside `check-gate` and `open-pr`. The
  `gh` binary comes from env `FACTORY_GH` (default `gh`) so tests can stub it.
  `check-gate` additionally reads the live cluster with `kubectl` (and parses
  YAML with `yq`) for the chart-pin check in point 7: that is a read of the k3s
  API on the LAN, never Paperclip, and both binaries live on the Air.
- Nothing in this file talks to Paperclip. Orchestration — cutting the branch,
  opening the stage issues, waking an agent, watching a merge — is
  `agents/factory/engine.py` (ENGINE.md), which calls these subcommands and
  carries the board auth. The only `gh` calls left are `check-gate` and
  `open-pr`, read and PR-create, through the `FACTORY_GH` binary.
- Output: every subcommand prints exactly one JSON line on stdout
  (`{"ok": true|false, "check": "<name>", "reasons": [...]"}` plus the fields
  named per subcommand) and a short human summary on stderr.
  Exit codes: 0 = pass, 1 = the stage did not pass, 2 = usage or setup error
  (the check itself could not be trusted — a spec file unreadable, a check
  command that errored outside its protocol, `git`/`gh` refusing to run).

## 1. The spec

A work order's spec is the Paperclip document `spec` on the work-order issue:
markdown for people, plus **exactly one** fenced `json` block that the script
reads. The fenced block is delimited by ``` at line start, info string exactly
`json`. Zero or two-plus such blocks are a lint failure.

```json
{"repo": "gulasz101/homelab-2nd", "base": "main",
 "kind": "docs|tests|manifest|code|agent-rules",
 "allowedPaths": ["apps/foo/**", "docs/foo.md"],
 "acs": [{"id": "AC-1", "text": "one sentence", "check": "bash apps/foo/tests/foo-check.sh"}],
 "maxDiffLines": 400}
```

Fields (all required, no extra keys anywhere — unknown keys are a lint
failure so a typo cannot silently widen or narrow a gate):

| Field | Rule |
|---|---|
| `repo` | `OWNER/REPO`, one slash, both halves non-empty |
| `base` | non-empty string, the base branch name |
| `kind` | one of `docs`, `tests`, `manifest`, `code`, `agent-rules` |
| `allowedPaths` | list, ≥1 entry, each a non-empty glob (see glob rules) |
| `acs` | list, ≥1 entry, each exactly `{id, text, check}` |
| `maxDiffLines` | integer > 0 |
| `liveChecks` | optional; list, each exactly `{id, check}`: `id` is `LIVE-<n>` (unique), `check` one single-line command. The engine runs them from the repo root at the merge commit after Flux reports Ready (ENGINE.md, deploy_check); exit 0 = pass |
| `builderTestPaths` | optional (GUL-2204); list of >=1 exact repo-relative files (no glob, no `..`). Each must be a test path inside `allowedPaths`, and no AC `check` may name it. Green (and the Builder's guard) may change these files; red may not; every other test path stays frozen after red. Use it when the fix lives in a check script under `tests/`. `lint-spec` also refuses a spec whose `allowedPaths` are all test paths and that has no `builderTestPaths`: green could never change anything |

AC rules:

- `id` matches `AC-<n>` (`^AC-[0-9]+$`, no leading zeros), unique within the spec.
- `text` is one sentence for people; the script only requires it non-empty.
- `check` is exactly one command: non-empty, one line (no embedded newline).
  It runs with `bash -c` from the repo root. Several ACs may share one check
  by repeating the identical `check` string — the script then runs that
  command once for all of them.
- `check` must be able to **report**, or `lint-spec` refuses the spec (GUL-853).
  A command that prints no `AC-<n>: PASS|FAIL` line is a setup error in every
  stage: `check-red` answers `setup error: no AC line for AC-n`, the Tester
  cannot fix it, and the work order escalates without a single red run that
  could ever pass. So a check must either name every AC id it covers —
  `sh -c 'if test -f apps/a.txt; then echo "AC-1: PASS"; else echo "AC-1: FAIL missing"; exit 1; fi'`
  — or be a delegation to a script that does:
  `bash apps/api/tests/static-serving-check.sh` (`bash`, `sh`, `dash`, `zsh`,
  `python3`, `node`, `deno`, `bun`, `tsx` + optional flags + a path ending
  `.sh|.bash|.py|.js|.mjs|.cjs|.ts|.mts`). Anything else — a bare `test`/`grep`
  chain, `npx <tool> validate`, `bash -c '<something>'` — is refused with a
  reason naming the fix.
  **Do not use `test -f x && echo "AC-1: PASS" || echo "AC-1: FAIL x"`**: when
  the test fails that line prints FAIL and exits **0**, and point 2 makes
  "exit 0 with a FAIL line" a setup error — a different silence. The `if …
  then … else … exit 1; fi` shape is the one that satisfies both halves.
  This rule is static and lint-only: bash cannot be proven to print from its
  text, so the lint rejects the shapes that structurally cannot rather than
  claiming to prove the ones that can. `check-red` (which must see `FAIL`) and
  `check-green` (which must see `PASS`) are still the proof. `load_spec`, and
  therefore `check-red|green|gate|findings|verdicts|commit|open-pr`, do not
  apply this rule — a spec that slips past lint is still judged by its checks.

### Glob rules (`allowedPaths`, never-path globs)

Patterns match repo-relative POSIX paths. Translated to regex:

- `**/` matches zero or more leading path segments (`**/x` matches `x`, `a/x`, `a/b/x`);
- a trailing `/**` matches everything below (`apps/foo/**` matches `apps/foo/a/b` but not `apps/foo` itself);
- `**` elsewhere matches any characters including `/`;
- `*` matches within one segment (no `/`); `?` matches one non-`/` character;
- everything else is literal. Matching is case-sensitive.

## 2. AC check protocol

A check prints one line per AC it covers:

```
AC-<n>: PASS
AC-<n>: FAIL <reason>
```

- Exit 0 = every AC it covers passes. Exit 1 = at least one covered AC FAILs.
- A line for an AC the command was not assigned to, a missing `AC-` line for a
  covered AC, a contradiction (exit 0 with a FAIL line, exit 1 with only PASS
  lines), a forbidden exit code (anything but 0/1), or a check command the
  spec never names — all of these are a **setup error**, never a PASS/FAIL.
  A setup error makes the calling subcommand exit 2.
- `PASS`/`FAIL` parsing is case-sensitive; anything else on stdout is ignored.
  Stderr of a check passes through to the subcommand's stderr for debugging.
- **An AC that already passes on the base tree proves nothing (GUL-2228).** Before
  the red stage opens, the engine runs every check on the tree it cut at `baseSha`
  (`check-baseline`). An AC that reports `PASS` there can never go red: the order
  stalls as `SPEC-WRONG` naming the AC, and no stage issue is filed. A check that
  cannot run yet — no script, exit outside 0/1 — is not a `PASS`, and a
  `check-baseline` that could not run (exit 2) does not stall the order.

## 3. Findings (Reviewer output, document `findings`)

Markdown with exactly one fenced `json` block, same fence rule as the spec:
a list, possibly empty (empty list = no findings). Each element is exactly:

```json
{"id": "F-1", "file": "path", "line": 12, "severity": "blocking|minor", "claim": "one sentence"}
```

- `id` matches `^F-[0-9]+$`, unique; `file` is a non-empty repo-relative path;
  `line` is an integer ≥ 1; `claim` non-empty.

## 4. Verdicts (Verifier output, document `verdicts`)

One fenced `json` block, a list of exactly:

```json
{"id": "F-1", "verdict": "confirmed|rejected|unproven", "evidence": "the command run and the output line, or file:line"}
```

- ids unique, `evidence` non-empty. Every finding gets exactly one verdict;
  no extra ids.

## 5. Never paths (`agents/factory/never-paths.json`)

ADR-093 decision 6. A changed path matching any rule below can never be
touched by a factory work order; no gate waives it. Shapes:

- `globs`: paths matching (glob rules above) are never paths, any status.
- `newFilesUnder`: path prefixes; a **newly added** file under one is a never
  path (edits of existing files are not). This is `docs/adr/` — a new ADR is
  Wojtek's.
- Content rules on changed YAML/JSON text files (any indent, line start `kind:`):
  - `forbiddenKinds`: `Secret`, `Cluster`, `ScheduledBackup`, `PersistentVolumeClaim`
    (CNPG clusters/backups, PVCs);
  - `forbiddenSopsKey`: a file whose new version has a root-level `sops:` map is
    SOPS-encrypted — never path ("anything SOPS-encrypted").
  Files whose new version does not exist (deleted) are judged on their text in
  the base commit. The tunnel manifests are covered by
  `**/cloudflared-*.yaml` and `**/*tunnel*` (tokens, configmaps, namespaces).

**Which list (GUL-2238).** Without arguments `check-gate` reads the list shipped
next to `factory.py`, exactly as before. `--never-paths-ref REF` reads it at
`REF` instead — the engine passes the PR's base commit, so a branch cannot
delete the globs that condemn it — and `--never-paths PATH` names the file
inside the repo (default `agents/factory/never-paths.json`). A list that is
missing or unreadable at `REF` is a **setup error** (exit 2), never a pass: a
gate with no list proves nothing. Repos declare their own in `engine.json`;
without one a repo gets the shipped list, and the engine will not merge on its
own (ENGINE.md).

## 6. Diff and path classification

"The diff from SHA to the working tree" always means the union of:

- `git diff --name-status <SHA>` (committed + staged + unstaged vs the SHA),
- `git ls-files --others --exclude-standard` (untracked, .gitignored excluded).

Rename entries count both sides as touched. Statuses: `A` = added (new),
`M` = modified, `D` = deleted, `R` = renamed.

**Test paths** use exactly `looksLikeTestPath` in
`agents/factory-guard/policy.ts`: a path segment `tests` or `test` (case
insensitive) that is not the last segment, or a basename matching
`.test.<ext>`, `_test.<ext>`, or `test_*.py`. `factory.py` reimplements it and
`agents/factory/tests/` runs both implementations over ≥20 sample paths and
asserts they agree — a drift fails CI.

## 7. Subcommands

Every subcommand prints the one JSON line + stderr summary, exits 0/1/2.

| Subcommand | Passes (exit 0) when |
|---|---|
| `lint-spec --spec FILE` | the spec follows point 1 (block found & parseable; a broken/unparseable JSON block is a lint **failure**, exit 1; an unreadable FILE is exit 2), including the reporting rule for every `check` |
| `check-red --repo DIR --base SHA --spec FILE` | the diff SHA→worktree touches only test paths, all inside `allowedPaths`; every AC's check runs and reports `AC-n: FAIL`; no setup errors |
| `check-baseline --repo DIR --spec FILE` | no AC's check reports `AC-n: PASS` in the tree at DIR (the base tree a red stage would start from). A check that cannot run yet — no script, exit outside 0/1 — is not a `PASS`; a shared check may report `FAIL` for one AC and `PASS` for another, and only the passing AC is blamed. Reasons name each passing AC. Used by the engine before it opens the red stage (GUL-2228) |
| `check-green --repo DIR --red SHA --spec FILE` | every test path is byte-identical to the red commit (worktree contents; a new untracked test path is a violation); every changed path is inside `allowedPaths`; every AC reports `PASS`; if the repo has `scripts/check.sh`, it runs (`bash scripts/check.sh`, repo root) and must exit 0. **Main's own work is not stage work (GUL-1801):** for each touched path, when the stage's diff red→worktree for that path is identical to `git diff <red> origin/main -- <path>` (same status, same content), it came from `main` and is dropped before the `allowedPaths` check and before the test-path byte comparison; the JSON lists those paths under `fromMain`. A path the stage really changed still fails, and a test path main touched while the stage also changed it fails too |
| `check-findings --repo DIR --base SHA --findings FILE` | findings follow point 3; every `file` is in the diff SHA→worktree; every `line` exists in the new version (file readable, ≥ `line` lines) |
| `check-verdicts --findings FILE --verdicts FILE` | points 3 + 4; every finding has exactly one verdict, no extra ids. JSON adds `"blockingConfirmed": ["F-…"]` = blocking findings with verdict `confirmed`, and `"blockingFindings"`: the same findings in order, each as `{id, file, line, claim, evidence}` (evidence = the verifier's own words). The ids are for logic; the detail is for the fix-round brief, so the next round does not have to go and find it (GUL-1929) |
| `check-gate --pr OWNER/REPO#N --spec FILE [--split-safety] [--never-paths PATH] [--never-paths-ref REF]` | the check run named `check` on the PR head commit has state SUCCESS; no changed path is a never path (globs, newFilesUnder, content rules on each changed YAML's new-version text at head; the list from `--never-paths-ref` when given, else the shipped one — point 5); `additions + deletions ≤ 3 × maxDiffLines` (between 1× and 3× the gate still passes and the JSON carries `"sizeNote": "size note: N lines > maxDiffLines M"`; only above 3× is it a failure, GUL-1730); every HelmRelease the PR changes pins a chart version at or above the one the cluster runs (ADR-097, below). On a pass it takes the PR out of draft (`gh pr ready`), so a passing gate is what makes a PR mergeable (GUL-1801) |
| `commit --repo DIR --stage red\|green --issue GUL-N` | stages all changes and commits `factory(GUL-N): <stage>` + trailer `Co-Authored-By: Paperclip <noreply@paperclip.ing>`; refuses (exit 1) **before staging** when the change set breaks the stage scope: `red` = every touched path is a test path, `green` = no touched path is a test path. JSON adds `"sha": "<new commit sha>"`. The change set = point-6 diff vs HEAD (unborn HEAD: untracked files only). A second run on a clean tree whose HEAD is already `factory(GUL-N): <stage>` is not an error: it passes and returns that HEAD sha, so a stage that died after its commit can be re-run (GUL-497) |
| `push --repo DIR --issue GUL-N` | pushes the checkout's branch to origin (`git push -u origin <branch>`, never `--force`); refuses (exit 1) on `main`/`master`. JSON adds `"branch"` and `"sha"`. Used when the PR already exists, so a later round's commit reaches the PR head (GUL-1267 F-1) |
| `open-pr --repo DIR --issue GUL-N --title T [--ready]` | current branch is not `main`/`master` (refuse, exit 1); `git push -u origin <branch>` (never `--force`); `gh pr create` with body linking the work order: `Work order: [GUL-N](https://paperclip.voitech.dev/GUL/issues/GUL-N)`. Creates the PR **as a draft** — the draft is the guard that stops a merge landing a round the factory has not passed, because the merge card is only raised after the gate and the gate marks it ready (GUL-1801). `--ready` creates a normal PR for a caller that already knows the round is over. JSON adds `"url": "<PR url>"` and `"draft": true|false`. Repo comes from `git remote get-url origin` |

`--pr OWNER/REPO#N` splits on the last `#`.

A PR between 1× and 3× `maxDiffLines` passes with one line of honesty instead of a
block (GUL-1730): the engine prepends that `size note: N lines > maxDiffLines M` to
the gate stage comment **and** to the work order's `in_review` comment, where the
merge is decided. A cap that stopped a green, reviewed, verified PR over 59 lines
(GUL-1597: 559 against 500, the PM raised the spec by hand) bought nothing and
cost a morning; a PR nobody could review in one sitting is still a hard stop.

### `check-gate` gh calls (exact, so a stub can serve them)

1. `gh pr view <N> --repo OWNER/REPO --json headRefOid,baseRefOid,additions,deletions,files`
2. `gh pr checks <N> --repo OWNER/REPO --json name,state`
3. for every changed path ending `.yaml`/`.yml`:
   `gh api "/repos/OWNER/REPO/contents/<path>?ref=<headRefOid>"` (JSON, base64 `content`)
4. with `--never-paths-ref REF`:
   `gh api "/repos/OWNER/REPO/contents/<never-paths path>?ref=REF"` (JSON, base64 `content`)

A missing `check` run, a non-SUCCESS state, or a gh call that errors/returns
unparseable output → not a pass (gh errors are setup errors, exit 2).

### `check-gate` local check: chart pin vs cluster (GUL-552, ADR-097)

A chart pin is a floor as well as a ceiling: `17.0.0` merged while the cluster
ran `17.3.0` downgraded Open WebUI into an unusable database. So when the PR
changes a HelmRelease document (column-0 `kind: HelmRelease` at head, test paths
and never-path globs excluded), the gate also runs, from the tooling checkout:

```
bash scripts/helmrelease-pin-vs-cluster.sh <base-sha> <pr-head-ref>
```

- The script owns the judgement and the wording; it is also the documented way
  for a human to run the same check by hand on an ordinary PR (ADR-097).
- `check-gate` fetches the PR head into `refs/factory/pr-N` and the base tip
  before calling it, because the tooling checkout only carries `main`. A head
  that does not resolve to the sha `gh pr view` reported is a setup error, not
  a pass: a stale ref would diff the wrong commits.
- Exit 0 → no reason added. Exit 1 → each `FAIL …` line on stdout becomes one
  gate reason. Anything else (2 = cluster unreachable, no `kubectl`/`yq`,
  unreadable YAML, unknown ref) is a **setup error, exit 2** — the check never
  passes when it could not read the cluster.
- It is not part of `scripts/check.sh`: CI has no cluster access. The gate runs
  on the Air, which has `kubectl` and `yq`. `FACTORY_GATE_REPO` points the check
  at another checkout (the self-test uses it with a `kubectl` stub).

## 8. Exit-code recap

| Code | Meaning |
|---|---|
| 0 | stage passed |
| 1 | stage did not pass (a real violation, or a refused operation) |
| 2 | usage/setup error: inputs unreadable, git/gh broken, check protocol violated |

## 9. Orchestration

It is not in this file any more. `agents/factory/engine.py` owns the work order,
its stages and the merge watch, and ENGINE.md is its contract: it reads the spec,
opens one issue per stage, wakes that stage's agent with the brief, runs the
checks in point 7 against the stage checkout, commits, pushes, opens the PR,
gates it, and merges it once the round passed. This file stays the thing a stage
is judged by, and nothing else.
