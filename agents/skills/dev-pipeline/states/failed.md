# STATE: failed

Read `halt_reason` (and any echoed context) from the `driver advance` output.

**First, restore the user's index.** The authoring stages' `snapshot-baseline` stages the whole tree (`write-tree` needs a populated index) and nothing unstages it — on the `done` path `commit-manifest` puts it back, but a `failed` run has no commit, so without this the pipeline's staging (run artifacts, build/test caches, `plan.md`) is left in the user's index and the *next* run's capture would record it as "what the user had staged":
```bash
python3 <driver_path> restore-index --run <run_dir>
```
Read the JSON:
- `ok: true`, `restored: true` → done. Relay any `unstaged_during_run` paths: staged after the run began and now unstaged (the files themselves are untouched; the pipeline's own staging is already filtered out, so what remains is most likely the user's).
- `ok: true`, `restored: false` → nothing to restore. `reason` says why: `not_a_git_repo`, `no_capture` (the run never reached an authoring stage), or `already_restored` (a previous pass through this state already did it — leaving the index alone is correct, since anything staged since is the user's). Not an error.
- `ok: false`, `reason: "restore_failed"` → tell the user the index could not be fully restored and to inspect `git status` in the echoed `work_root`; the pipeline's staging may still be there. Continue reporting the failure below either way.

**Then tell the user the run's edits are still in the working tree, and what that means for the next run.** `restore-index` puts the *index* back but deliberately leaves the files alone — the failed run's partial code is still in `work_root`, which is usually what you want for debugging. But since 8.0.0 `driver init` **refuses to start on a dirty tracked tree**, so the next `/dev-pipeline` run will stop and list exactly those files. Say so up front, and give them the choice: keep the work (commit it), discard it (`git -C <work_root> restore <paths>`), or stash it. **Do not offer `--allow-dirty` as the easy way past this** — here it means "fold the failed run's leftovers into the next run's commit", which is almost never what they want; mention it only if they ask to keep the partial work in place.

**Worktree run (echoed `worktree_branch` is set):** do **not** merge or clean up. Unlike `done.md`, a failed run's worktree + branch are **preserved as-is** for debugging — the failure is likely visible in the worktree's own state (partial edits, a failing test run, etc.), and auto-discarding it would destroy that evidence. Tell the user where it lives (the echoed `work_root`) and how to remove it once they're done: `python3 <driver_path> cleanup-worktree --run <run_dir>` (safe — it only force-removes the worktree checkout and safe-deletes the branch if it's already merged elsewhere; it never merges anything itself).

**`halt_reason: "environment"`**
Stop immediately. Report:
- Which stage failed (build/install/test) and, if the advance echoed `phase: "red_test"`, that it happened during **RED verification** (so it is a toolchain/framework setup problem, not a code defect).
- The `failure_details` and `log_excerpt`.
- Ask the user:
  > "This failure appears to be an environment or configuration issue, not a code defect. Please check:
  > - Are all dependencies (including the test framework) installed?
  > - Is the toolchain (compiler, runtime, etc.) available?
  > - Are `build_instruction` / `install_instruction` / `test_instruction` in `.dev-pipeline/dev-pipeline.config.json` correct?
  > After fixing, deal with this run's leftover edits (above) and restart the pipeline."

  Do **not** edit `.dev-pipeline/dev-pipeline.config.json` yourself to "fix" the instructions and retry — surface the proposed change and let the user apply it (Global Rule 10).

**`halt_reason: "iteration-exhausted"`**
Report:
- Which budget was exhausted. The `outcome` in `state.json` history distinguishes them: `test_fail_exhausted` (green test), `review_fail_exhausted` (review), `red_not_confirmed_exhausted` (the authored tests kept passing with no implementation — the tests are likely vacuous; point the user at the test author output), or `implementor_blocked_on_tests_exhausted` (an author↔implementor standoff over whether the tests or the production code is wrong never converged — either side may have driven it: the implementor via `status:"blocked", blocked_on:"tests"`, or the test author via `status:"blocked", blocked_on:"implementation"`; point the user at both sides' concerns in `attempts.md`). The latter two share the `test_implementation` iteration budget, so exhaustion may reflect either failure mode.
- The last failure details / review findings, and a summary of all attempts from `attempts.md`.
- If the advance echoed a `hint` (TDD review exhaustion, or an author↔implementor standoff), surface it **as-is** — it already names what to inspect (e.g. that the blocking findings may point at tests that contradict the contract rather than a production defect, or that both the tests and the production code need inspecting).

There is no further automatic action from a `failed` state. Stop after reporting.
