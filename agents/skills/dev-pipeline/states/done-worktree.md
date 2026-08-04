# STATE: done — worktree merge  (`--worktree` runs only)

**Goal:** Rebase this run's worktree branch onto its base and fast-forward it back into `project_root`, then tear the worktree down.

`states/done.md` [Step 2] sends you here **only when the echoed `worktree_branch` is set**. A normal run never reads this file. Return to `states/done.md` [Step 3] when you are done here, whether this succeeded or stopped.

`project_root` is the user's **real checkout**, so the driver verifies both checkouts are ready before touching anything, stops at the first failure, and never leaves `project_root` mid-merge.

- [Step 1] **Rebase and fast-forward:**
  ```bash
  python3 <driver_path> finalize-worktree --run <run_dir>
  ```
  It checks `project_root` is back on `worktree_base_ref` and clean of tracked changes, checks `work_root` is on `worktree_branch` and clean, drops untracked leftovers there, rebases onto the base's live tip, and fast-forwards `project_root` onto the result — linear history, no merge commit. **Every path it reports (`dirty_paths`, `conflicting_files`) is repository-root-relative**, unlike the `work_root`-relative paths elsewhere in a run; pass them to the user as-is. Route on `reason`:
  - `ok: true`, `reason: null` → merged. Proceed to [Step 2].
  - `ok: true`, `reason: "already_merged"` → `project_root` was already at the branch tip (e.g. the user merged by hand). Nothing was merged now; still proceed to [Step 2].
  - `project_root_wrong_branch` / `project_root_dirty` → tell the user: "This run's worktree branch (`<worktree_branch>`) is ready to merge, but `<project_root>` is not on `<worktree_base_ref>` or has uncommitted tracked changes. Switch back to `<worktree_base_ref>`, make sure it's clean, then re-run this step (or finish manually: `git -C <work_root> rebase <worktree_base_ref>`, then `git -C <project_root> merge --ff-only <worktree_branch>`, then `python3 <driver_path> cleanup-worktree --run <run_dir>`)." Nothing was touched. (A worktree created from a detached HEAD the user can no longer reproduce is expected to need this manual path — there is no branch identity to verify a return to.)
  - `rebase_in_progress` → a rebase is **already** stopped mid-conflict in `work_root`, from an earlier attempt. Show `conflicting_files` and give the user the two paths below. **Do not tell them to commit or discard** — they are mid-resolution.
  - `rebase_conflict` → the rebase this call started hit a conflict and stopped. Show `conflicting_files`. **Do not run `git rebase --abort` yourself** — the user may already be resolving it, and discarding that silently would be worse than leaving it. Give two distinct paths, each with its own next action (do not conflate them into one generic "then re-run"):
    - **Resolve and `git -C <work_root> rebase --continue`** — once the rebase reports done, re-run this step (it re-checks everything and proceeds to the merge), or finish manually: `git -C <project_root> merge --ff-only <worktree_branch>`, then `python3 <driver_path> cleanup-worktree --run <run_dir>`.
    - **Abort with `git -C <work_root> rebase --abort`** — recoverable: restores the pre-rebase branch, nothing is lost. This alone does **not** resolve the conflict — re-running this step will hit it again. Only re-run once something has actually changed the outcome.
  - `rebase_failed` → the rebase failed for a reason that is **not** a conflict (`conflicting_files` is empty). Relay `message` verbatim; this is not something to retry blindly.
  - `ff_failed` → the fast-forward was refused. `message` says which of the two causes applies: `project_root`'s branch moved again (a race — re-running this step is the correct recovery), or an untracked file in `project_root` collides with a path the rebased commits add (re-running alone will loop — the user must move/remove/commit it first).
  - `work_root_wrong_head` / `work_root_dirty` → a precondition failure in the worktree, **not** a rebase conflict. Show the offending paths and ask the user to commit or discard them in `work_root` (or investigate why HEAD moved) before re-running.
  - `status_failed` → `git status` itself failed, so cleanliness could not be established and nothing was touched. This is a broken repository (a corrupt `.git/index` is the usual cause), **not** a dirty tree — do not tell the user to commit or discard anything. Relay `message` verbatim and ask them to repair the repository, then re-run this step.

  The worktree and branch are preserved on every failure above — nothing is lost, nothing is retried automatically. Go back to `states/done.md` [Step 3] with the failure reported.

- [Step 2] **Tear down** (only after [Step 1] returned `ok: true`):
  ```bash
  python3 <driver_path> cleanup-worktree --run <run_dir>
  ```
  Report `worktree_removed` / `branch_removed` to the user. `branch_removed: false` should not happen right after a successful merge — if it does, relay `branch_error` and leave it for the user rather than forcing a delete.

- [Step 3] Return to `states/done.md` [Step 3] and finish the state.

**Checklist:**
- [ ] `finalize-worktree` called and routed **by its `reason`**, never by reading git output yourself
- [ ] A `rebase_in_progress` was never answered with "commit or discard"
- [ ] On success `cleanup-worktree` ran; on failure the worktree/branch were left preserved with the recovery path matching that reason
- [ ] Returned to `states/done.md` [Step 3]
