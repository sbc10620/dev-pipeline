# STATE: test_implementation  (TDD only)

**Goal:** Run the test-author runner to write tests from the contract, enforce the role boundary, record the manifest, advance.

The advance that landed here echoed `directive: run_test_implementor`, `iter_dir`, `tdd_mode`, and **`work_root`**. The driver persisted the test author's context (`contract_path`, `focus`, `framework_instruction`, `test_paths`, and — on a re-entry — the red-not-confirmed note, the reviewer findings, or the implementor's concern that the tests contradict the contract) to `<iter_dir>/stage-input.json`. **The git bookkeeping below is the driver's, not yours**: `snapshot-baseline` / `collect-delta` / `repair-boundary` resolve `work_root` from the run themselves (the isolated worktree checkout under `--worktree`, see `states/init.md`) — do not write git commands of your own here, and in particular never revert a boundary violation by hand.

- [Step 1] **Stage a boundary/manifest baseline.** This snapshots the "before" state as a **tree object** so [Step 4] sees only the test author's changes — the tree, not the index, is the baseline, so a path re-staged with its own `git add` is still caught (see AGENTS.md's Change manifest section, 7.5.1):
  ```bash
  python3 <driver_path> snapshot-baseline --run <run_dir>
  ```
  Read the JSON:
  - `ok: true`, `git: false` → `work_root` is not a git repository. Skip the boundary guard in [Step 4] and note to the user it cannot be enforced.
  - `ok: true`, `reason: "already_snapshotted"` → a baseline for this state/iteration already exists and was **kept**. A correct no-op, not an error — proceed to [Step 2]. (It is what protects you from re-baselining over the test author's own output; the driver, not you, decides when a re-snapshot is legitimate.)
  - `ok: true` otherwise → a fresh baseline was taken; proceed.
  - `ok: false` → **stop and report** the `reason`/`message` (`add_failed`, `write_tree_failed`, `tree_unresolvable`). Do not proceed to [Step 2] without a baseline.

- [Step 2] **Run the test author:**
  ```bash
  python3 <driver_path> run-stage --run <run_dir> --role test_implementor --stage-input <iter_dir>/stage-input.json
  ```
  The runner writes tests only (its configured tool envelope has no Bash; the driver enforces the prompt) and its (now-mandatory since 6.6.0) status JSON to the exact path the output directive gave it. For a bash runner, **run this in the foreground and wait for it to return** — the recommended default per [SKILL §Role Execution](../SKILL.md#-role-execution); backgrounding it means polling it, which costs an orchestrator turn per check and buys nothing. **Before launching**, raise your host's own command cap for the call and — for a call you expect to take a while — point the user at `<iter_dir>/test_implementor-runner.log` (streamed live) to `tail -f`. Background it only on that section's exceptions (a host cap too low for this runner, a user asking to be kept posted, a prior killed attempt); if a foreground call is killed you get no `run-stage` JSON at all — handle it per that section, never by inventing a result. Read the JSON:
  - **`mode` is `main-session`/`subagent`** → execute the test author per [SKILL §Role Execution](../SKILL.md#-role-execution) (file role: the executor writes tests and its status JSON; then `driver finalize-stage` validates it) — do not stop here. Once `finalize-stage` returns `ok: true` you are the orchestrator again (SKILL §Role Execution): continue with the rest of this state — [Step 3]'s result-status check runs first, then [Step 4]'s empty-delta guard catches a no-op.
  - `ok: true` → a valid status JSON was produced; proceed to [Step 3] (result-status check), then [Step 4].
  - `ok: false` → every runner failed to produce a valid result; stop and report the `attempts` (since 6.6.0 this now also covers a runner that wrote tests but failed to produce a valid status JSON, not just a nonzero exit).

- [Step 3] **Check the test author's result status — FIRST, before the empty-delta guard in [Step 4].** This file is mandatory since 6.6.0: `run-stage`/`finalize-stage` already validated it before reporting `ok: true` above, so by the time you reach this step it is guaranteed to exist and be schema-valid — read it directly with no separate validation call (same procedure as `states/implementation.md`'s equivalent step). **`status: "blocked"`**: deliberate outcome — **skip [Step 4]'s empty-delta guard entirely, but still run the rest of Step 4 (baseline validation, boundary check, manifest) on whatever partial delta exists** before advancing (this covers two distinct cases per `dp-test-implementor.md`: an AC the test author could not test at all (Rule 11, `blocked_on: "contract"`), or — on a repair pass — tests it verified correct while the production code is the gap (Rule 12, `blocked_on: "implementation"`)); skipping the boundary/manifest step would let a partial out-of-bounds edit pass unchecked or miss the commit/review scope entirely. Relay `summary`/`concern` to the user as-is ("The test author reported a blocking concern: `<concern>`. On a repair pass, `blocked_on: "implementation"` makes the driver route to the implementor to fix the production code; otherwise this may mean the plan needs revision." — the schema now requires `concern` and `blocked_on` to both be present whenever `status` is `blocked`, so `concern` is always available here), and ask whether to stop for plan revision or continue anyway. If continuing, run Step 4 as above, then call `driver advance` — the driver's [Step 5] `advance` decides the destination from `blocked_on` (do **not** route it yourself). **`status: "implemented"`**: proceed to [Step 4]'s empty-delta check as usual.

- [Step 4] **Boundary check + manifest** (skip entirely if [Step 1] reported `git: false`). The driver validates the baseline, picks the tree-based or fallback form, and writes the delta one `work_root`-relative path per line — you never assemble git commands or route paths through a shell variable:
  ```bash
  python3 <driver_path> collect-delta --run <run_dir>
  ```
  Relay any `warnings` to the user: `fallback_used: true` means the baseline was unusable and a path the runner staged itself may be missing from this delta.

  **Empty-delta guard** (skip if [Step 3] found a `blocked` status): `empty: true` means the author made no change — re-run [Step 2] once asking for actual tests; if still empty, stop and report. Once the guard has passed (or was skipped for a `blocked` status), pass the file to check-boundary:
  ```bash
  python3 <driver_path> check-boundary --run <run_dir> --role test_implementation --changed-file <iter_dir>/changed-paths.txt
  ```
  Parse the JSON (relay any `warnings` to the user regardless of outcome — a path containing embedded whitespace, not fatal, just worth a look):
  - `ok: true` → record the manifest with the final delta, then [Step 5]:
    ```bash
    python3 <driver_path> record-changes --run <run_dir> --changed-file <iter_dir>/changed-paths.txt
    ```
  - `ok: false`, `reason: "no_match"` → **stop**. `test_paths` is likely misconfigured for this layout; report the message and ask the user to fix `llm.test_implementor.test_paths`. Do not loop, and **do not run `repair-boundary`** — on this reason `violating` is every file the author produced, so reverting would delete the whole output over a config typo (the driver refuses it for the same reason).
  - `ok: false`, `reason: "out_of_bounds"` → **hand the revert to the driver, never to a shell command of your own:**
    ```bash
    python3 <driver_path> repair-boundary --run <run_dir> --role test_implementation
    ```
    It reverts each violating path from the baseline tree when the path exists there and removes it only on a **confirmed absence** — never on a `checkout` failure, which is what made a real incident destructive (CHANGELOG 7.5.2/7.5.3). Read the JSON: `reverted`/`removed` say what it did, `mode` says whether a valid baseline was available, `failed` lists paths it could not repair, and `remaining` is the post-revert delta. On `ok: false` with `reason: "unsafe_path"` **stop and report** — nothing was changed on disk. Otherwise re-run [Step 2] **once**, then re-run `collect-delta` + `check-boundary`. If still `out_of_bounds`, stop and report.

- [Step 5] Call driver advance:
  ```bash
  python3 <driver_path> advance --run <run_dir>
  ```
  Then follow `states/<next_state>.md` (`red_test` in the red phase, `implementation` on a repair pass when the test author reported `status: "blocked"` + `blocked_on: "implementation"` (tests verified correct, production code is the gap), or `test` on any other repair pass).

**Checklist:**
- [ ] `snapshot-baseline` called before run-stage; `ok: false` stopped the run, `already_snapshotted` was treated as a correct no-op
- [ ] `run-stage --role test_implementor` returned `ok: true`, **or** a `mode` handoff was executed and `finalize-stage` returned `ok: true`
- [ ] (bash runner) ran in the **foreground** and waited rather than backgrounding + polling (background only on [SKILL §Role Execution](../SKILL.md#-role-execution)'s exceptions); for a long call, pointed the user at `<iter_dir>/test_implementor-runner.log` before launching
- [ ] Checked the result-status file BEFORE the empty-delta guard; a `blocked` status was relayed to the user with their decision on how to proceed, and never triggered a spurious re-execute nor a manual route (the driver's `advance` picks the destination from `blocked_on`)
- [ ] Empty-delta guard applied when no `blocked` status was found
- [ ] Delta computed with `collect-delta` and passed via `--changed-file`; any `fallback_used`/`warnings` relayed; boundary check passed (or `no_match` reported **without** a repair attempt / a single `repair-boundary` + re-run performed on `out_of_bounds`); manifest recorded with the final, post-revert delta
- [ ] `driver advance` called; followed the reported `next_state`
