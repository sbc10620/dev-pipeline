# STATE: implementation

**Goal:** Run the implementor runner to write (and build-check) production code, enforce the role boundary (TDD), record the manifest, advance.

The advance that landed here echoed `directive: run_implementor`, `iter_dir`, `tdd_mode`, and **`work_root`**. The driver persisted the implementor's full context (`contract_path`, `design_instruction`, `build_instruction`, `test_paths`, retry/failure context — including, when the test author rerouted here with `blocked_on: "implementation"`, its `note` that the tests were verified correct and the production code is the gap) to `<iter_dir>/stage-input.json` — you do not assemble any of it. **The git bookkeeping below is the driver's, not yours**: `snapshot-baseline` / `collect-delta` / `repair-boundary` resolve `work_root` from the run themselves (the isolated worktree checkout under `--worktree`, see `states/init.md`) — do not write git commands of your own here, and in particular never revert a boundary violation by hand.

- [Step 1] **Stage a boundary/manifest baseline.** This snapshots the "before" state as a **tree object** so [Step 4] sees only the implementor's changes — the tree, not the index, is the baseline, so a path the implementor (or the `build_instruction` it runs via Bash) re-staged with its own `git add` is still caught (see AGENTS.md's Change manifest section, 7.5.1):
  ```bash
  python3 <driver_path> snapshot-baseline --run <run_dir>
  ```
  Read the JSON:
  - `ok: true`, `git: false` → `work_root` is not a git repository. Skip the boundary guard in [Step 4] and tell the user it cannot be enforced.
  - `ok: true`, `reason: "already_snapshotted"` → a baseline for this state/iteration already exists and was **kept**. This is a correct no-op, not an error — proceed to [Step 2]. (It is what protects you from re-baselining over the implementor's own output; the driver, not you, decides when a re-snapshot is legitimate.)
  - `ok: true` otherwise → a fresh baseline was taken; proceed.
  - `ok: false` → **stop and report** the `reason`/`message` (`add_failed`, `write_tree_failed`, `tree_unresolvable`). Do not proceed to [Step 2] without a baseline.

- [Step 2] **Run the implementor:**
  ```bash
  python3 <driver_path> run-stage --run <run_dir> --role implementor --stage-input <iter_dir>/stage-input.json
  ```
  The runner edits production code in `work_root`, build-checks it, and writes its (now-mandatory since 6.6.0) status JSON to the exact path the output directive gave it — this is the one permitted `.dev-pipeline/` write, alongside which the driver still enforces a bash runner's tool envelope (no test/install stages) via the configured command; you do not pass any flags. For a bash runner, **run this in the foreground and wait for it to return** — the recommended default per [SKILL §Role Execution](../SKILL.md#-role-execution); backgrounding it means polling it, which costs an orchestrator turn per check and buys nothing. **Before launching**, raise your host's own command cap for the call and — for a call you expect to take a while — point the user at `<iter_dir>/implementor-runner.log` (streamed live) to `tail -f`. Background it only on that section's exceptions (a host cap too low for this runner, a user asking to be kept posted, a prior killed attempt); if a foreground call is killed you get no `run-stage` JSON at all — handle it per that section, never by inventing a result. Read the JSON:
  - **`mode` is `main-session`/`subagent`** → execute the implementor per [SKILL §Role Execution](../SKILL.md#-role-execution) (file role: the executor edits production code and writes its status JSON; then `driver finalize-stage` validates it) — do not stop here. Once `finalize-stage` returns `ok: true` you are the orchestrator again (SKILL §Role Execution): continue with the rest of this state — [Step 3]'s result-status check runs first, then [Step 4]'s empty-delta guard catches a no-op with no `blocked` status.
  - `ok: true` → a valid status JSON was produced; proceed to [Step 3] (result-status check), then [Step 4].
  - `ok: false` → every runner failed to produce a valid result; stop and report the `attempts` (since 6.6.0 this now also covers a runner that edited code but failed to produce a valid status JSON, not just a nonzero exit).

- [Step 3] **Check the implementor's result status — FIRST, before the empty-delta guard in [Step 4].** This file is mandatory since 6.6.0: `run-stage`/`finalize-stage` already validated it before reporting `ok: true` above, so by the time you reach this step it is guaranteed to exist and be schema-valid — read it directly with no separate validation call:
  - **`status: "blocked"`**: a deliberate outcome — **skip the empty-delta guard in [Step 4] entirely, but still run the rest of Step 4 (boundary check, manifest) on whatever partial delta exists** before advancing; Rule 11 explicitly allows the implementor to leave partial changes, and skipping the boundary/manifest step would let those changes silently miss the commit/review scope (or, under `--worktree`, be lost entirely when the worktree is later cleaned up) and let an out-of-bounds test edit pass unchecked. Relay `summary`/`concern` to the user prominently, **wording it by `blocked_on`** (the schema requires `concern` and `blocked_on` to both be present whenever `status` is `blocked`, so `concern` is always available here):
    - `blocked_on: "contract"`: "The implementor flagged this plan as unimplementable as written: `<concern>`. You may want to revise plan.md."
    - `blocked_on: "tests"`: "The implementor believes the authored tests — not the contract — are wrong: `<concern>`. Continuing will send this to the test author to verify, not directly revise the plan."
    Ask whether to (a) stop here so they can revise the plan, or (b) continue anyway (the implementor may be wrong, or a retry with different reasoning might succeed). If continuing, run Step 4 as above, then call `driver advance` — it reads this same file and decides the next state itself: TDD + `blocked_on: "tests"` routes to `test_implementation` (the implementor believes the tests, not the contract, are at fault), everything else routes to `test` as normal (do not treat this as a routing decision you make yourself, Global Rule 1 still applies).
  - **`status: "implemented"`**: proceed to [Step 4]'s empty-delta check as usual — a claimed-implemented result with an empty delta is a genuine contradiction, not a silent pass-through.

- [Step 4] **Compute the implementor delta and record the manifest** (skip entirely if [Step 1] reported `git: false`). The driver validates the baseline, picks the tree-based or fallback form, and writes the delta one `work_root`-relative path per line — you never assemble git commands or route paths through a shell variable:
  ```bash
  python3 <driver_path> collect-delta --run <run_dir>
  ```
  Relay any `warnings` to the user: `fallback_used: true` means the baseline was unusable and a path the runner staged itself may be missing from this delta.

  **Empty-delta guard** (skip if [Step 3] found a `blocked` status): `empty: true` means the role did not run — re-execute [Step 2] once, stating that nothing was produced; if still empty, stop and report (the handoff equivalent of `all_runners_failed`).
  - **Boundary check — only when `tdd_mode` is true.** The implementor must not have touched test files:
    ```bash
    python3 <driver_path> check-boundary --run <run_dir> --role implementation --changed-file <iter_dir>/changed-paths.txt
    ```
    - `ok: true` → proceed (relay any `warnings` — a path containing embedded whitespace; not fatal, just worth a look).
    - `ok: false`, `reason: "touched_tests"` → **hand the revert to the driver, never to a shell command of your own:**
      ```bash
      python3 <driver_path> repair-boundary --run <run_dir> --role implementation
      ```
      It reverts each violating path from the baseline tree when the path exists there and removes it only on a **confirmed absence** — never on a `checkout` failure, which is what made a real incident destructive (CHANGELOG 7.5.2/7.5.3). Read the JSON: `reverted`/`removed` say what it did, `mode` says whether a valid baseline was available, `failed` lists paths it could not repair, and `remaining` is the post-revert delta. On `ok: false` with `reason: "unsafe_path"` **stop and report** — nothing was changed on disk. Otherwise re-run [Step 2] **once**, then re-run `collect-delta` + `check-boundary`. If still `touched_tests`, stop and report.
  - **Record the manifest** (both modes) — using the **final, post-revert** file:
    ```bash
    python3 <driver_path> record-changes --run <run_dir> --changed-file <iter_dir>/changed-paths.txt
    ```
    Relay any `warnings` here too, same reason as above.

- [Step 5] Call driver advance:
  ```bash
  python3 <driver_path> advance --run <run_dir>
  ```
  Then follow `states/<next_state>.md` (usually `test`, or `test_implementation` if the implementor reported the tests contradict the contract — see the reported `next_state`, never assume it).

**Checklist:**
- [ ] `snapshot-baseline` called before run-stage; `ok: false` stopped the run, `already_snapshotted` was treated as a correct no-op
- [ ] `run-stage --role implementor` returned `ok: true`, **or** a `mode` handoff was executed and `finalize-stage` returned `ok: true`; else stopped/reported
- [ ] (bash runner) ran in the **foreground** and waited rather than backgrounding + polling (background only on [SKILL §Role Execution](../SKILL.md#-role-execution)'s exceptions); for a long call, pointed the user at `<iter_dir>/implementor-runner.log` before launching
- [ ] Checked the result-status file BEFORE the empty-delta guard; a `blocked` status was relayed to the user with their decision on how to proceed, and never triggered a spurious re-execute
- [ ] Empty-delta guard applied when no `blocked` status was found
- [ ] (TDD) boundary check passed (or single re-run performed); any `warnings` relayed
- [ ] Delta computed with `collect-delta` and passed via `--changed-file`; any `fallback_used`/`warnings` relayed; a revert (if any) went through `repair-boundary`, never a hand-written git command; manifest recorded with the final, post-revert delta
- [ ] `driver advance` called; followed the reported `next_state`
