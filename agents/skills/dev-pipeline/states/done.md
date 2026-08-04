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
  - `failed` → paths that could not be staged, each with git's own error text. **Relay every one in full.** This is normal and NOT fatal on its own: a multi-iteration run legitimately reverts files it created, and each such path fails here. For a path whose error says `refused:`, the driver rejected it as unsafe (it escaped `work_root`) — that one is worth a closer look. For a path containing embedded whitespace, add a one-line note that it may be several paths concatenated by a shell-quoting bug.
  - `all_paths_failed: true` → **no commit was made**; every manifest path failed to stage. Tell the user plainly: "If this run legitimately reverted everything it produced, that's fine; if not, the manifest may be corrupted (see the failures above) — inspect `<run_dir>/changed-manifest.txt` before re-running." Do not report the run as a silent no-op.
  - `preexisting_staged` (non-empty) → **warn the user**: they had staged their own changes to these paths and the pipeline has now committed its own version, so their staged content is gone. List the paths.
  - `preexisting_dirty` (non-empty) → **warn the user**: these are files they were already changing when the run began — uncommitted edits (an `--allow-dirty` run) or untracked files (any run) — that the pipeline also touched, so **their work went into this commit** alongside the pipeline's, under its message. An untracked one also just became tracked. List the paths and note they can split the commit with `git reset --soft HEAD~1` if they want the two separated. Reported from what actually got staged, so it only ever names paths really in the commit — and on the `ok: false` path above nothing was committed at all, so ignore it there.
  - `unstaged_during_run` (non-empty) → **tell the user**: these were staged after the run began and have been unstaged (the files themselves are untouched). The pipeline's own staging and the paths it just committed are already filtered out, so what remains is most likely theirs. List the paths.
  - `index_restored: false` → tell the user the index may not have been fully restored.

- [Step 2] **Merge the worktree branch back** — only if the echoed `worktree_branch` is set (this run used `--worktree`). **Skip this step entirely for a normal run.** Otherwise follow `states/done-worktree.md` and return here for [Step 3]: it holds the whole rebase / fast-forward / teardown procedure, including every failure `reason` and the recovery path that matches it.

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
- [ ] Every `failed` path relayed in full, `all_paths_failed` reported as "no commit was made", and any `preexisting_staged` / `preexisting_dirty` / `index_restored: false` warned about — never silently swallowed
- [ ] (worktree run) `states/done-worktree.md` followed and its checklist satisfied
- [ ] Retrospective output with the orchestrator model and a section per state that ran (TDD states included only when tdd_mode)
- [ ] Self-evolution skipped or done conservatively (mirror re-synced and committed separately via `sync-skill-mirror`, against `project_root`, if any change)
- [ ] Next-step recommendations provided
