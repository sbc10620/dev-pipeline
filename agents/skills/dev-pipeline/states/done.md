# STATE: done

**Goal:** Commit, merge and clean up a worktree run, retrospective feedback, optional self-evolution, next-step recommendations.

**Completing [Step 1] (the commit) is not the end of this state** — continue through [Step 6] (or the applicable skip conditions in between) before telling the user the run is finished; the checklist below lists everything that must be true first.

- [Step 1] **Commit.** The advance that landed here echoed `tdd_mode`, `run_self_evolution`, `work_root`, `worktree_branch`, and `worktree_base_ref` — use them; do not read `config.snapshot.json`. The driver commits against `work_root` (the worktree's own branch under `--worktree`; [Step 2] is what brings it into `project_root`), staging **only** the files the pipeline produced so untracked junk — cscope/ctags/build caches — never gets committed. Give it a one-line summary and a Co-Authored-By value naming **your own model** (the LLM running this skill); if you cannot determine it, use `dev-pipeline orchestrator`. `<noreply@dev-pipeline.local>` is a literal git-trailer email — leave it as-is:
  ```bash
  python3 <driver_path> commit-manifest --run <run_dir> --message "<summary>" --co-author "<orchestrator model> <noreply@dev-pipeline.local>"
  ```
  It commits through a **temporary index**, so anything the user had staged themselves is left alone, and it restores the index the authoring stages staged into. Do NOT push. (In TDD, the authored tests are part of the implementation and are committed normally.) Read the JSON:
  - `git: false` → not a git repository. Tell the user the commit was skipped and **continue to [Step 3]** — the rest of this state still applies.
  - **`ok: false`** (`reason: "commit_failed"` or `"read_tree_failed"`) → no commit was made. `commit_failed` is most often the project's own gate rejecting it — a `pre-commit`/`commit-msg` hook, or `commit.gpgsign` with no usable key (the driver commits with `git commit` precisely so those still apply). Relay `message` verbatim, tell the user nothing was committed, and **stop** — do not retry, and do not attempt the commit yourself. The index has still been restored (`index_restored`).
  - `commit` → the new commit SHA; `staged` lists what went in.
  - `failed` → paths that could not be staged, each with git's own error text. **Relay every one in full.** This is normal and NOT fatal on its own: a multi-iteration run legitimately reverts files it created, and each such path fails here. For a path whose error says `refused:`, the driver rejected it as unsafe (it escaped `work_root`) — that one is worth a closer look. For a path containing embedded whitespace, add a one-line note that it may be several paths concatenated by a shell-quoting bug (CHANGELOG 7.4.0).
  - `all_paths_failed: true` → **no commit was made**; every manifest path failed to stage. Tell the user plainly: "If this run legitimately reverted everything it produced, that's fine; if not, the manifest may be corrupted (see the failures above) — inspect `<run_dir>/changed-manifest.txt` before re-running." Do not report the run as a silent no-op.
  - `preexisting_staged` (non-empty) → **warn the user**: they had staged their own changes to these paths and the pipeline has now committed its own version, so their staged content is gone. List the paths.
  - `unstaged_during_run` (non-empty) → **tell the user**: these were staged after the run began and have been unstaged (the files themselves are untouched). The pipeline's own staging and the paths it just committed are already filtered out, so what remains is most likely theirs. List the paths.
  - `index_restored: false` → tell the user the index may not have been fully restored.

- [Step 2] **Rebase and merge the worktree branch, then clean up** — only if the echoed `worktree_branch` is set (this run used `--worktree`). Skip this entire step for a normal run. `project_root` is the user's **real checkout**, so the driver verifies both checkouts are ready before touching anything, stops at the first failure, and never leaves `project_root` mid-merge:
  ```bash
  python3 <driver_path> finalize-worktree --run <run_dir>
  ```
  It checks `project_root` is back on `worktree_base_ref` and clean of tracked changes, checks `work_root` is on `worktree_branch` and clean, drops untracked leftovers there, rebases onto the base's live tip, and fast-forwards `project_root` onto the result — producing linear history with no merge commit. **Every path it reports (`dirty_paths`, `conflicting_files`) is repository-root-relative**, unlike the `work_root`-relative paths elsewhere in a run; pass them to the user as-is. Route on `reason`:
  - `ok: true`, `reason: null` → merged. Proceed to the cleanup below.
  - `ok: true`, `reason: "already_merged"` → `project_root` was already at the branch tip (e.g. the user merged by hand). Nothing was merged now; still proceed to cleanup.
  - `project_root_wrong_branch` / `project_root_dirty` → tell the user: "This run's worktree branch (`<worktree_branch>`) is ready to merge, but `<project_root>` is not on `<worktree_base_ref>` or has uncommitted tracked changes. Switch back to `<worktree_base_ref>`, make sure it's clean, then re-run this step (or finish manually: `git -C <work_root> rebase <worktree_base_ref>`, then `git -C <project_root> merge --ff-only <worktree_branch>`, then `python3 <driver_path> cleanup-worktree --run <run_dir>`)." Nothing was touched. (A worktree created from a detached HEAD the user can no longer reproduce is expected to need this manual path — there is no branch identity to verify a return to.)
  - `rebase_in_progress` → a rebase is **already** stopped mid-conflict in `work_root`, from an earlier attempt. Show `conflicting_files` and give the user the two paths below. **Do not tell them to commit or discard** — they are mid-resolution.
  - `rebase_conflict` → the rebase this call started hit a conflict and stopped. Show `conflicting_files`. **Do not run `git rebase --abort` yourself** — the user may already be resolving it, and discarding that silently would be worse than leaving it. Give two distinct paths, each with its own next action (do not conflate them into one generic "then re-run"):
    - **Resolve and `git -C <work_root> rebase --continue`** — once the rebase reports done, re-run this step (it re-checks everything and proceeds to the merge), or finish manually: `git -C <project_root> merge --ff-only <worktree_branch>`, then `python3 <driver_path> cleanup-worktree --run <run_dir>`.
    - **Abort with `git -C <work_root> rebase --abort`** — recoverable: restores the pre-rebase branch, nothing is lost. This alone does **not** resolve the conflict — re-running this step will hit it again. Only re-run once something has actually changed the outcome.
  - `rebase_failed` → the rebase failed for a reason that is **not** a conflict (`conflicting_files` is empty). Relay `message` verbatim; this is not something to retry blindly.
  - `ff_failed` → the fast-forward was refused. `message` says which of the two causes applies: `project_root`'s branch moved again (a race — re-running this step is the correct recovery), or an untracked file in `project_root` collides with a path the rebased commits add (re-running alone will loop — the user must move/remove/commit it first).
  - `work_root_wrong_head` / `work_root_dirty` → a precondition failure in the worktree, **not** a rebase conflict. Show the offending paths and ask the user to commit or discard them in `work_root` (or investigate why HEAD moved) before re-running.

  The worktree and branch are preserved on every failure above — nothing is lost, nothing is retried automatically.
  - **Cleanup** (only after `ok: true`):
    ```bash
    python3 <driver_path> cleanup-worktree --run <run_dir>
    ```
    Report `worktree_removed` / `branch_removed` to the user. `branch_removed: false` should not happen right after a successful merge — if it does, relay `branch_error` and leave it for the user rather than forcing a delete.

- [Step 3] **Update the project's agent memory doc** (`AGENTS.md`, the open standard read by Codex/Cline/Cursor/…; some hosts use `CLAUDE.md`, often a symlink to it — update whichever the project has) — only if there is genuinely new context worth adding. Be conservative.

- [Step 4] **Workflow Retrospective Feedback** — Review `state.json` history and report the **orchestrator (main session) model** by name, and for each state that actually ran report **which runner/method carried out the work**. Include the `test_implementation` and `red_test` sections **only when `tdd_mode` is true** (omit them when tdd_mode is false):

  ```markdown
  ## Workflow Retrospective Feedback

  _Orchestrator (main session) model: <model executing this skill>._

  ### planning / init state
  - Method: conversational planner (dp-planner.md) if run with --request, else the user's plan.md; config set via --update-config; init validated the config + contract
  - <issues, or "No issues">

  ### test_implementation state   (TDD only)
  - Runner/method: <e.g. bash runner (config.runners.test_implementor)>
  - <issues across all iterations, or "No issues">

  ### red_test state   (TDD only)
  - Runner/method: <e.g. bash runner (config.runners.tester)>
  - <issues, e.g. RED not confirmed and re-authoring, or "No issues">

  ### implementation state
  - Runner/method: <e.g. bash runner (config.runners.implementor)>
  - <issues, or "No issues">

  ### test state
  - Runner/method: <e.g. bash runner (config.runners.tester)>
  - <issues, or "No issues">

  ### review state
  - Runner/method: <e.g. bash runner(s) per config.runners.reviewer order>
  - <issues, or "No issues">
  ```

  Fill each `Runner/method` with the concrete agent/command actually used; note multi-iteration states. Be honest — if the workflow was not followed precisely (an advance out of order, a skipped validation, a boundary re-run), note it. (Worktree runs: note whether the rebase/merge in [Step 2] needed manual intervention.)

- [Step 5] **Self-evolution** — only if the echoed `run_self_evolution` is true.
  - Use the retrospective findings as input. Identify which agent `.md` files (or SKILL.md / its `states/*.md`) need updating.
  - If your host provides a dedicated advisory/code-review capability, consult it first; otherwise apply only clearly necessary changes.
  - Edit only the **canonical** `.agents/` tree, and **resolve every path against `project_root`, not your current directory** (your cwd may be a subdirectory) — this is independent of `work_root`/`--worktree`: the skill/agent prose always lives in and is committed from `project_root`, never the worktree. These are the sole files self-evolution may touch: `<project_root>/.agents/skills/dev-pipeline/agents/dp-planner.md`, `<project_root>/.agents/skills/dev-pipeline/agents/dp-implementor.md`, `<project_root>/.agents/skills/dev-pipeline/agents/dp-test-implementor.md`, `<project_root>/.agents/skills/dev-pipeline/agents/dp-tester.md`, `<project_root>/.agents/skills/dev-pipeline/agents/dp-reviewer.md`, `<project_root>/.agents/skills/dev-pipeline/SKILL.md`, and `<project_root>/.agents/skills/dev-pipeline/states/*.md`.
  - Notify the user that source-repo files are NOT updated.
  - **If any changed, commit them.** The driver re-syncs the whole `.agents/` skill into the `.claude/` copy Claude Code loads from (replacing the tree wholesale, so the two never partially diverge — file-by-file mirroring risks the host silently loading stale prose) and commits both trees:
    ```bash
    python3 <driver_path> sync-skill-mirror --project <project_root> --commit "dev-pipeline self-evolution: <one-line summary>"
    ```
    Codex/Cursor/etc. read `.agents/` directly, so they need no mirror; the mirror is refreshed **only where one already exists** (a project with no `.claude/` is left alone — `reason: "no_mirror"`). Do NOT push. Skip this whole bullet if nothing changed. Read the JSON: `committed` says whether a commit was made, `mirrored` whether the copy was refreshed; `reason: "source_missing"` means the canonical tree is gone — report it, the existing mirror was left untouched.

- [Step 6] **Next-step recommendations** — suggest 2–3 concrete next actions for the user.

**Checklist:**
- [ ] `commit-manifest` called (or `git: false` reported and the state continued anyway)
- [ ] Every `failed` path relayed in full, `all_paths_failed` reported as "no commit was made", and any `preexisting_staged` / `index_restored: false` warned about — never silently swallowed
- [ ] (worktree run) `finalize-worktree` called and routed **by its `reason`**, not by reading git output yourself; on success `cleanup-worktree` ran, otherwise the worktree/branch were left preserved with the recovery path that matches that reason (and a `rebase_in_progress` was never answered with "commit or discard")
- [ ] Retrospective output with the orchestrator model and a section per state that ran (TDD states included only when tdd_mode)
- [ ] Self-evolution skipped or done conservatively (mirror re-synced and committed separately via `sync-skill-mirror`, against `project_root`, if any change)
- [ ] Next-step recommendations provided
