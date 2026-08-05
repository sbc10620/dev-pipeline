# STATE: test_implementation  (TDD only)

**Goal:** Run the test-author runner to write tests from the contract, enforce the role boundary, record the manifest, advance.

The advance that landed here echoed `directive: run_test_implementor`, `iter_dir`, `tdd_mode`, and **`work_root`**. The driver persisted the test author's context (`contract_path`, `focus`, `framework_instruction`, `test_paths`, and — on a re-entry — the red-not-confirmed note, the reviewer findings, or the implementor's concern that the tests contradict the contract) to `<iter_dir>/stage-input.json`. **The git bookkeeping below is the driver's, not yours**: each subcommand resolves `work_root` from the run itself (the isolated worktree checkout under `--worktree`, see `states/init.md`) — write no git commands of your own here, and never revert a boundary violation by hand.

- [Step 1] **Stage a boundary/manifest baseline** so [Step 4] sees only the test author's changes:
  ```bash
  python3 <driver_path> snapshot-baseline --run <run_dir>
  ```
  Read the JSON:
  - `ok: true`, `git: false` → `work_root` is not a git repository. The boundary guard cannot be enforced; note that to the user and proceed.
  - `ok: true`, `reason: "already_snapshotted"` → a baseline for this state/iteration already exists and was **kept**. A correct no-op, not an error — proceed. (It is what protects the test author's own output from being baselined over; the driver, not you, decides when a re-snapshot is legitimate.)
  - `ok: true` otherwise → a fresh baseline was taken; proceed.
  - `ok: false` → **stop and report** the `reason`/`message` (`add_failed`, `write_tree_failed`, `tree_unresolvable`). Do not proceed without a baseline.

- [Step 2] **Run the test author:**
  ```bash
  python3 <driver_path> run-stage --run <run_dir> --role test_implementor --stage-input <iter_dir>/stage-input.json
  ```
  The runner writes tests only (its configured tool envelope has no Bash) and its **mandatory** status JSON to the path the output directive gave it. For a bash runner, **run this in the foreground and wait** — see [SKILL §Role Execution](../SKILL.md#-role-execution) for the host command cap to raise first, the `<iter_dir>/test_implementor-runner.log` to point the user at, the narrow exceptions that justify backgrounding, and what to do if the call is killed. Read the JSON:
  - **`mode` is `main-session`/`subagent`** → execute the test author per [SKILL §Role Execution](../SKILL.md#-role-execution) (file role: the executor writes tests and its status JSON; then `driver finalize-stage` validates it) — do not stop here. Once `finalize-stage` returns `ok: true` you are the orchestrator again: continue with [Step 3], then [Step 4].
  - `ok: true` → a valid status JSON was produced; proceed to [Step 3].
  - `ok: false` → every runner failed to produce a valid result; stop and report the `attempts`. (This covers a runner that wrote tests but produced no valid status JSON, not just a nonzero exit.)

- [Step 3] **Check the test author's result status — FIRST, before [Step 4]'s empty-delta guard.** `run-stage`/`finalize-stage` already validated this file before reporting `ok: true`, so read it directly with no separate validation call (same procedure as `states/implementation.md`'s equivalent step).
  - **`status: "blocked"`** — a deliberate outcome. **Skip [Step 4]'s empty-delta guard, but still run [Step 4] itself** on whatever partial delta exists: skipping it would let a partial out-of-bounds edit pass unchecked or miss the commit/review scope entirely. Two distinct cases per `dp-test-implementor.md`: an AC the author could not test at all (`blocked_on: "contract"`), or — on a repair pass — tests it verified correct while the production code is the gap (`blocked_on: "implementation"`). Relay `summary`/`concern` as-is ("The test author reported a blocking concern: `<concern>`. On a repair pass, `blocked_on: "implementation"` makes the driver route to the implementor to fix the production code; otherwise this may mean the plan needs revision."), and ask whether to stop for plan revision or continue. If continuing, run [Step 4], then [Step 5] — **the driver's `advance` picks the destination from `blocked_on`; do not route it yourself.**
  - **`status: "implemented"`** → proceed to [Step 4]'s empty-delta check as usual.

- [Step 4] **Compute the delta, check the boundary, record the manifest** — one call (skip entirely if [Step 1] reported `git: false`):
  ```bash
  python3 <driver_path> finish-authoring --run <run_dir> --role test_implementation
  ```
  It validates the baseline, writes the delta one `work_root`-relative path per line, checks the role boundary against it, and records the manifest — **stopping before the manifest if the boundary failed**, so the manifest only ever sees a post-repair delta. Read the JSON:
  - Relay every entry in `warnings` (a `fallback_used` delta means the baseline was unusable and a path the runner staged itself may be missing; a path containing embedded whitespace is not fatal, just worth a look).
  - **Empty-delta guard** (skip if [Step 3] found a `blocked` status): `delta.empty: true` means the author made no change — re-run [Step 2] once asking for actual tests; if still empty, stop and report.
  - `next_action: "advance"` → proceed to [Step 5].
  - `next_action: "stop"` (`boundary.reason: "no_match"`) → **stop**. `test_paths` is likely misconfigured for this layout; report the message and ask the user to fix `llm.test_implementor.test_paths`. Do not loop, and **do not run `repair-boundary`** — on this reason `violating` is every file the author produced, so reverting would delete the whole output over a config typo (the driver refuses it for the same reason).
  - `next_action: "repair"` (`boundary.reason: "out_of_bounds"`) → **hand the revert to the driver, never to a shell command of your own:**
    ```bash
    python3 <driver_path> repair-boundary --run <run_dir> --role test_implementation
    ```
    Read the JSON: `reverted`/`removed` say what it did, `mode` says whether a valid baseline was available, `failed` lists paths it could not repair, `remaining` is the post-revert delta. On `ok: false` with `reason: "unsafe_path"` **stop and report** — nothing was changed on disk. Otherwise re-run [Step 2] **once**, then re-run this step. If still `out_of_bounds`, stop and report.

- [Step 5] Call driver advance:
  ```bash
  python3 <driver_path> advance --run <run_dir>
  ```
  Then follow `states/<next_state>.md` (`red_test` in the red phase, `implementation` on a repair pass when this review round also raised production findings **or** the test author reported `blocked_on: "implementation"`, or `test` on any other repair pass).

**Checklist:**
- [ ] `snapshot-baseline` called before run-stage; `ok: false` stopped the run, `already_snapshotted` treated as a correct no-op
- [ ] `run-stage --role test_implementor` returned `ok: true`, or a `mode` handoff was executed and `finalize-stage` returned `ok: true`
- [ ] (bash runner) ran in the foreground; user pointed at the runner log before a long call
- [ ] Result status checked BEFORE the empty-delta guard; a `blocked` status relayed with the user's decision, never routed by hand
- [ ] `finish-authoring` run; `warnings` relayed; empty-delta guard applied unless `blocked`
- [ ] `next_action` honoured: `stop` on `no_match` **without** a repair attempt; at most one `repair-boundary` + re-run on `out_of_bounds`
- [ ] `driver advance` called; followed the reported `next_state`
