# STATE: test  (GREEN)

**Goal:** Run the tester runner, advance. (Reached after implementation, or after a test-repair pass in TDD.) `run-stage` succeeding means a *valid result* was produced; the driver's `advance` interprets pass/fail.

The advance that landed here echoed `directive: run_tester` and `iter_dir`. The driver persisted the tester context (the three `*_instruction`s) to `<iter_dir>/stage-input.json`, with `output_file` set to `<iter_dir>/test-result.json`.

- [Step 1] **Run the tester:**
  ```bash
  python3 <driver_path> run-stage --run <run_dir> --role tester --stage-input <iter_dir>/stage-input.json
  ```
  The runner executes the configured build/install/test and writes a schema-valid `test-result.json` to `<iter_dir>`. For a bash runner, **run this in the foreground and wait for it to return** — the recommended default per [SKILL §Role Execution](../SKILL.md#-role-execution); backgrounding it means polling it, which costs an orchestrator turn per check and buys nothing. **Before launching**, raise your host's own command cap for the call and — for a call you expect to take a while — point the user at `<iter_dir>/tester-runner.log` (streamed live) to `tail -f`. Background it only on that section's exceptions (a host cap too low for this runner, a user asking to be kept posted, a prior killed attempt); if a foreground call is killed you get no `run-stage` JSON at all — handle it per that section, never by inventing a result. Read the JSON:
  - **`mode` is `main-session`/`subagent`** → execute the tester per [SKILL §Role Execution](../SKILL.md#-role-execution) (json role: the executor runs build/install/test and writes `test-result.json` to `output_file`; then `driver finalize-stage` validates it), then continue to [Step 2] below and call driver advance — do not stop here.
  - `ok: true` → a valid result was written; continue to [Step 2] below and call driver advance — do not stop here.
  - `ok: false` → every runner failed to produce a valid result; stop and report the `attempts`. **Do NOT run the build/install/test yourself** (Global Rule 3 — a handoff is a `mode` result, handled by the bullet above, never `ok: false`).

- [Step 2] **A failing `test-result.json` is `driver advance`'s input, not a task for you.** Whatever `test-result.json` says — even after you performed a role yourself as `main-session` earlier in this run (typically the implementor) and have the code fresh in context — do not patch the code or tests by hand. Call driver advance:
  ```bash
  python3 <driver_path> advance --run <run_dir>
  ```
  On a code-failure retry (`next_state == "implementation"`) the driver **records the failure to `attempts.md` automatically** (`failure_details` + `log_excerpt`) — you do not log it yourself, and you do not fix it yourself either; `next_state == "implementation"` means the driver is dispatching the implementor to do that.

- [Step 3] Follow `states/<next_state>.md` (`review` on pass, `implementation` on a code failure, `failed` if exhausted/environment). **A passing test run is not the end** — `review` still has to approve before this run is finished.

**Checklist:**
- [ ] `run-stage --role tester` returned `ok: true` (valid `test-result.json` written), **or** a `mode` handoff was executed and `finalize-stage` returned `ok: true`; else stopped/reported
- [ ] (bash runner) ran in the **foreground** and waited rather than backgrounding + polling (background only on [SKILL §Role Execution](../SKILL.md#-role-execution)'s exceptions); for a long call, pointed the user at `<iter_dir>/tester-runner.log` before launching
- [ ] `driver advance` called; followed the reported `next_state` (the driver auto-recorded any retry failure)
- [ ] A failing result was left for `driver advance` to route, not hand-fixed
