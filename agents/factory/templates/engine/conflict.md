## Your job: [conflict] {{workOrder}} — resolve the base merge

Work order: **{{workOrder}}** — {{workOrderTitle}}
Repo `{{repo}}`, branch `{{branch}}`, base `{{conflictBase}}` at `{{conflictBaseSha}}`.

First: `cd "$PAPERCLIP_WORKSPACE_CWD"`. That folder is this work order's own git
worktree (`{{worktree}}`). Work only there.

You are the **Builder**. PR #{{prNumber}} is CONFLICTING with its base, so GitHub
never built a merge ref and the `check` workflow could not start. The engine
already merged `{{conflictBase}}` into the worktree with `git merge --no-ff
--no-commit`. The merge is still in progress and the conflicted files carry git's
conflict markers:

   {{conflictPaths}}

1. Resolve every hunk in every one of those files: keep the branch's change and
   the base's change together where both make sense. Read both sides
   (`git log --oneline HEAD`, `git log --oneline MERGE_HEAD`, `git diff`) before
   you choose. The change the stages already passed must survive.
2. Leave **no** file with conflict markers (`<<<<<<<`, `=======`, `>>>>>>>`). The
   judge refuses a resolution that still carries them.
3. Do **not** edit a test path. Every test file (`**/tests/**`, `**/test/**`,
   `**/*.test.*`, `**/*_test.*`, `**/test_*.py`) is frozen: a conflict in one of
   them is a stall, never a resolution, and a round that edits one is refused.
4. Commit the merge with `git commit` and nothing else: one merge commit of the
   checked head and `{{conflictBase}}`, no fixup commit on top of it. Do not push
   and do not rebase — the engine pushes that one commit when it accepts the
   resolution.

Then end the run with this one call. It is the last thing you do; the comment is
your report:

```
curl -s -X PATCH "$PAPERCLIP_API_URL/api/issues/$PAPERCLIP_TASK_ID" \
  -H "Authorization: Bearer $PAPERCLIP_API_KEY" \
  -H "X-Paperclip-Run-Id: $PAPERCLIP_RUN_ID" \
  -H "Content-Type: application/json" \
  -d '{"status": "done", "comment": "<short report: the conflicted paths and how each was resolved>"}'
```
