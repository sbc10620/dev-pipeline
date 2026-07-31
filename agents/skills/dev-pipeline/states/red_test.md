# STATE: red_test  (TDD only)

**Goal:** Prove the freshly authored tests FAIL before any code exists (the RED phase). **A failing test run is the success condition the driver checks.** Here, `run-stage` succeeding means the tester produced a *valid result*, not that tests passed — the driver's `advance` interprets pass/fail.

The advance that landed here echoed `directive: run_tester`, `iter_dir`, and `tdd_mode`. The driver persisted the tester context (the three `*_instruction`s and a RED-phase classification note) to `<iter_dir>/stage-input.json`, with `output_file` set to `<iter_dir>/red-test-result.json`.

- [Step 1] **Run the tester:**
  ```bash
  python3 <driver_path> run-stage --run <run_dir> --role tester --stage-input <iter_dir>/stage-input.json
  ```
  The runner executes the configured build/install/test and writes a schema-valid `red-test-result.json` to `<iter_dir>`. For a bash runner, **run this in the foreground and wait for it to return** — the recommended default per [SKILL §Role Execution](../SKILL.md#-role-execution); backgrounding it means polling it, which costs an orchestrator turn per check and buys nothing. **Before launching**, raise your host's own command cap for the call and — for a call you expect to take a while — point the user at `<iter_dir>/tester-runner.log` (streamed live) to `tail -f`. Background it only on that section's exceptions (a host cap too low for this runner, a user asking to be kept posted, a prior killed attempt); if a foreground call is killed you get no `run-stage` JSON at all — handle it per that section, never by inventing a result. Read the JSON:
  - **`mode` is `main-session`/`subagent`** → execute the tester per [SKILL §Role Execution](../SKILL.md#-role-execution) (json role: the executor runs build/install/test and writes `red-test-result.json` to `output_file`; then `driver finalize-stage` validates it), then continue to [Step 2] below and call driver advance — do not stop here.
  - `ok: true` → a valid result was written; continue to [Step 2] below and call driver advance — do not stop here (its pass/fail is the driver's to interpret).
  - `ok: false` → every runner failed to produce a valid result (a tooling problem, not a RED/GREEN outcome); stop and report the `attempts`. **Do NOT run the build/install/test yourself** (Global Rule 3 — a handoff is a `mode` result, handled by the bullet above, never `ok: false`).

- [Step 2] **A RED-not-confirmed result is `driver advance`'s input, not a task for you.** Do not rewrite or strengthen the tests yourself, even if you can see exactly why they passed. Call driver advance:
  ```bash
  python3 <driver_path> advance --run <run_dir>
  ```
  The driver interprets `red-test-result.json`:
  - **tests failed (RED confirmed)** → `next_state: implementation`.
  - **tests passed (RED not confirmed)** → `next_state: test_implementation` (re-author stronger tests), or `failed` if the budget is exhausted.
  - **environment failure** → `failed` (`halt_reason: environment`).

  On a RED-not-confirmed retry (`next_state: test_implementation`) the driver **records the vacuous-tests note to `attempts.md` automatically** — you do not log it yourself.

- [Step 3] Follow `states/<next_state>.md`.

**Checklist:**
- [ ] `run-stage --role tester` returned `ok: true` (valid `red-test-result.json` written), **or** a `mode` handoff was executed and `finalize-stage` returned `ok: true`; else stopped/reported
- [ ] (bash runner) ran in the **foreground** and waited rather than backgrounding + polling (background only on [SKILL §Role Execution](../SKILL.md#-role-execution)'s exceptions); for a long call, pointed the user at `<iter_dir>/tester-runner.log` before launching
- [ ] `driver advance` called; followed the reported `next_state` (the driver auto-recorded any RED-not-confirmed note)
- [ ] A RED-not-confirmed result was left for `driver advance` to route (to `test_implementation`), not hand-fixed
