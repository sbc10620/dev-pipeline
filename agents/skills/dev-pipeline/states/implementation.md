# STATE: implementation

**Goal:** Run the implementor runner to write (and build-check) production code, enforce the role boundary (TDD), record the manifest, advance.

The advance that landed here echoed `directive: run_implementor`, `iter_dir`, `tdd_mode`, and **`work_root`**. The driver persisted the implementor's full context (`contract_path`, `design_instruction`, `build_instruction`, `test_paths`, retry/failure context) to `<iter_dir>/stage-input.json` — you assemble none of it. Two distinct repair-pass entries both arrive here with a `note` plus, on the sequential-routing path, `findings`: the test author rerouted with `blocked_on: "implementation"` (its `note` states the tests were verified correct and the production code is the gap), or a review round raised production-code findings alongside test findings and the test author has just finished its own share (`note` says so; `findings` carries the production-owned findings in full, per `dp-implementor.md` Rule 14). **The git bookkeeping below is the driver's, not yours**: each subcommand resolves `work_root` from the run itself (the isolated worktree checkout under `--worktree`, see `states/init.md`) — write no git commands of your own here, and never revert a boundary violation by hand.

- [Step 1] **Stage a boundary/manifest baseline** so [Step 4] sees only the implementor's changes:
  ```bash
  python3 <driver_path> snapshot-baseline --run <run_dir>
  ```
  Read the JSON:
  - `ok: true`, `git: false` → `work_root` is not a git repository. The boundary guard cannot be enforced; tell the user and proceed.
  - `ok: true`, `reason: "already_snapshotted"` → a baseline for this state/iteration already exists and was **kept**. A correct no-op, not an error — proceed. (It is what protects the implementor's own output from being baselined over; the driver, not you, decides when a re-snapshot is legitimate.)
  - `ok: true` otherwise → a fresh baseline was taken; proceed.
  - `ok: false` → **stop and report** the `reason`/`message` (`add_failed`, `write_tree_failed`, `tree_unresolvable`). Do not proceed without a baseline.

- [Step 2] **Run the implementor:**
  ```bash
  python3 <driver_path> run-stage --run <run_dir> --role implementor --stage-input <iter_dir>/stage-input.json
  ```
  The runner edits production code in `work_root`, build-checks it, and writes its **mandatory** status JSON to the path the output directive gave it — the one permitted `.dev-pipeline/` write. You pass no flags; the tool envelope comes from the configured command. For a bash runner, **run this in the foreground and wait** — see [SKILL §Role Execution](../SKILL.md#-role-execution) for the host command cap to raise first, the `<iter_dir>/implementor-runner.log` to point the user at, the narrow exceptions that justify backgrounding, and what to do if the call is killed. Read the JSON:
  - **`mode` is `main-session`/`subagent`** → execute the implementor per [SKILL §Role Execution](../SKILL.md#-role-execution) (file role: the executor edits production code and writes its status JSON; then `driver finalize-stage` validates it) — do not stop here. Once `finalize-stage` returns `ok: true` you are the orchestrator again: continue with [Step 3], then [Step 4].
  - `ok: true` → a valid status JSON was produced; proceed to [Step 3].
  - `ok: false` → every runner failed to produce a valid result; stop and report the `attempts`. (This covers a runner that edited code but produced no valid status JSON, not just a nonzero exit.)

- [Step 3] **Check the implementor's result status — FIRST, before [Step 4]'s empty-delta guard.** `run-stage`/`finalize-stage` already validated this file before reporting `ok: true`, so read it directly with no separate validation call.
  - **`status: "blocked"`** — a deliberate outcome. **Skip [Step 4]'s empty-delta guard, but still run [Step 4] itself** on whatever partial delta exists: the implementor is allowed to leave partial changes, and skipping it would let those changes silently miss the commit/review scope (or, under `--worktree`, be lost when the worktree is cleaned up) and let an out-of-bounds test edit pass unchecked. Relay `summary`/`concern` prominently, worded by `blocked_on`:
    - `blocked_on: "contract"`: "The implementor flagged this plan as unimplementable as written: `<concern>`. You may want to revise plan.md."
    - `blocked_on: "tests"`: "The implementor believes the authored tests — not the contract — are wrong: `<concern>`. Continuing will send this to the test author to verify, not directly revise the plan."

    Ask whether to (a) stop so the user can revise the plan, or (b) continue anyway (the implementor may be wrong, or a retry with different reasoning might succeed). If continuing, run [Step 4], then [Step 5] — **the driver's `advance` reads this same file and picks the destination; do not route it yourself** (Global Rule 1 still applies).
  - **`status: "implemented"`** → proceed to [Step 4]'s empty-delta check as usual; a claimed-implemented result with an empty delta is a genuine contradiction, not a silent pass-through.

- [Step 4] **Compute the delta, check the boundary, record the manifest** — one call (skip entirely if [Step 1] reported `git: false`):
  ```bash
  python3 <driver_path> finish-authoring --run <run_dir> --role implementation
  ```
  It validates the baseline, writes the delta one `work_root`-relative path per line, checks the role boundary against it (TDD only — a legacy run has no test author to be walled off from, and `boundary` comes back `null`), and records the manifest — **stopping before the manifest if the boundary failed**, so the manifest only ever sees a post-repair delta. Read the JSON:
  - Relay every entry in `warnings` (a `fallback_used` delta means the baseline was unusable and a path the runner staged itself may be missing; a path containing embedded whitespace is not fatal, just worth a look).
  - **Empty-delta guard** (skip if [Step 3] found a `blocked` status): `delta.empty: true` means the role did not run — re-run [Step 2] once, stating that nothing was produced; if still empty, stop and report (the handoff equivalent of `all_runners_failed`).
  - `next_action: "advance"` → proceed to [Step 5].
  - `next_action: "repair"` (`boundary.reason: "touched_tests"`) → **hand the revert to the driver, never to a shell command of your own:**
    ```bash
    python3 <driver_path> repair-boundary --run <run_dir> --role implementation
    ```
    Read the JSON: `reverted`/`removed` say what it did, `mode` says whether a valid baseline was available, `failed` lists paths it could not repair, `remaining` is the post-revert delta. On `ok: false` with `reason: "unsafe_path"` **stop and report** — nothing was changed on disk. Otherwise re-run [Step 2] **once**, then re-run this step. If still `touched_tests`, stop and report.

- [Step 5] Call driver advance:
  ```bash
  python3 <driver_path> advance --run <run_dir>
  ```
  Then follow `states/<next_state>.md` (usually `test`, or `test_implementation` if the implementor reported the tests contradict the contract — read the reported `next_state`, never assume it).

**Checklist:**
- [ ] `snapshot-baseline` called before run-stage; `ok: false` stopped the run, `already_snapshotted` treated as a correct no-op
- [ ] `run-stage --role implementor` returned `ok: true`, or a `mode` handoff was executed and `finalize-stage` returned `ok: true`
- [ ] (bash runner) ran in the foreground; user pointed at the runner log before a long call
- [ ] Result status checked BEFORE the empty-delta guard; a `blocked` status relayed with the user's decision, never routed by hand
- [ ] `finish-authoring` run; `warnings` relayed; empty-delta guard applied unless `blocked`
- [ ] `next_action` honoured: at most one `repair-boundary` + re-run on `touched_tests`, never a hand-written git command
- [ ] `driver advance` called; followed the reported `next_state`
