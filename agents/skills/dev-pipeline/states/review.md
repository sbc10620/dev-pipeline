# STATE: review

**Goal:** Prepare the change diff, run the reviewer runner, advance (the driver applies the gate).

The advance that landed here echoed `directive: run_reviewer`, `iter_dir`, `contract_path`, `changes_diff` (the path the reviewer will read), `reviewer_config`, `reviewer_runners`, and **`work_root`**. The driver persisted the reviewer context to `<iter_dir>/stage-input.json`, with `output_file` set to `<iter_dir>/review-result.json`.

- [Step 1] **Write the change diff** to the echoed `changes_diff` path so the reviewer can read it:
  ```bash
  python3 <driver_path> prepare-review-diff --run <run_dir>
  ```
  The driver resolves the output path from the same echo you were given, scopes the diff to the pipeline's manifest when present (so unrelated/untracked files are not reviewed), marks new files intent-to-add **one path at a time** so they show as `new file` hunks (a plain `diff HEAD` omits untracked files — the reviewer has no Bash and sees only this diff), and restores the index afterwards. Read the JSON:
  - `stale_paths` — manifest entries that could not be marked (created then later reverted). Non-fatal; the diff still covers everything else.
  - `index_restored: false` → **tell the user**: intent-to-add marks may still be in `work_root`'s index. This is best-effort, not a guarantee — a process kill between the mark and the restore can leave them behind.
  - `fallback_used: true` → no manifest was present, so the diff covers everything under `work_root` rather than only the pipeline's own changes.

- [Step 2] **Run the reviewer — unconditionally.** Run it every time you land in this state, no matter what the landing echo did or did not contain: a present field, a missing field, an empty array is never evidence the reviewer doesn't need dispatching.
  ```bash
  python3 <driver_path> run-stage --run <run_dir> --role reviewer --stage-input <iter_dir>/stage-input.json
  ```
  The runner reviews the diff + contract (read-only on the code) and writes a schema-valid `review-result.json` to `<iter_dir>`. Its runner list and tool envelope live in `config.runners.reviewer`. For a bash runner, **run this in the foreground and wait** — see [SKILL §Role Execution](../SKILL.md#-role-execution) for the host command cap to raise first, the `<iter_dir>/reviewer-runner.log` to point the user at, the narrow exceptions that justify backgrounding, and what to do if the call is killed. Read the JSON:
  - **`mode` is `main-session`** — **before executing, always ask the user, even under `--auto-run`** (this is a runtime safety confirmation, not the approval gate `--auto-run` skips; this review would run in the same session as whatever came before it in this run — not guaranteed independent): "The reviewer is configured as `main-session` — it will review in this same session, not a fresh/independent one. Continue the review here, or open a **new session** first?" Give two options:
    - **Continue here** — proceed to execute the reviewer per [SKILL §Role Execution](../SKILL.md#-role-execution) (json role: the executor reads the diff + contract and writes `review-result.json` to `output_file`; then `driver finalize-stage` validates it), compacting first per the existing best-effort guidance, then **continue to [Step 3] below and call driver advance — do not stop here.** This holds even if the review **approves**: an approving verdict is not itself the end of the run (Global Rule 11) — only `driver advance` decides the next state, and it still routes to `states/done.md`, which has real finalization work left.
    - **Open a new session** — **stop here, do not execute the review, do not call `driver advance`.** Tell the user to open a new session and run:
      ```
      /dev-pipeline --resume <run_dir>
      ```
      The run stays parked at `review` — nothing here changes `state.json`, so `--resume` replays this exact landing echo, and that (fresh) session will be asked the same question again — answering "continue here" there is fine, since it genuinely is a new, independent session at that point.
  - **`mode` is `subagent`** → execute the reviewer per [SKILL §Role Execution](../SKILL.md#-role-execution) (json role: the executor reads the diff + contract and writes `review-result.json` to `output_file`; then `driver finalize-stage` validates it), then continue to [Step 3] below and call driver advance — do not stop here, even if it approves (Global Rule 11). **Note:** a subagent/main-session reviewer is not tool-sandboxed — if a strict read-only boundary matters here, use a `bash` reviewer instead (see the §Role Execution security note).
  - `ok: true` → a valid review result was written; continue to [Step 3] below and call driver advance — do not stop here, even if the review approves (Global Rule 11).
  - `ok: false` → every runner failed to produce a valid result; stop and report the `attempts`.

- [Step 3] **Blocking findings are `driver advance`'s input, not a task for you.** A `needs-revision`/blocking `review-result.json` is not yours to act on directly — not by editing the code, not by editing a test file — no matter how clear the fix looks. Call driver advance. The driver applies the configured gate and, on failure, tags each blocking finding with the `owner` that can fix it and routes by where they point (any test-file finding → `test_implementation` first; production-only → `implementation`). When a round raises **both**, the driver parks the production findings and hands them to the implementor as soon as the test author finishes, so one review round dispatches both roles:
  ```bash
  python3 <driver_path> advance --run <run_dir>
  ```
  On a review-failure retry the driver **records the blocking findings to `attempts.md` automatically** (verdict + summary + findings) — you do not log them yourself, and you do not fix them yourself either; the reported `next_state` is the role the driver is dispatching to fix them.

- [Step 4] Follow `states/<next_state>.md` **as returned by advance** — `states/done.md` if `next_state` is `done` (a passing review is not itself completion; `done.md` still commits, merges/cleans up a worktree, and may run self-evolution), `implementation`/`test_implementation` on a retry, `failed` if exhausted.

**Checklist:**
- [ ] Change diff written via `prepare-review-diff`; any `stale_paths` / `index_restored: false` / `fallback_used` relayed to the user
- [ ] If the reviewer was `main-session`, asked the user whether to continue here or open a new session — proceeded only per their answer
- [ ] `run-stage --role reviewer` was called (never skipped or pre-empted by what the landing echo did or didn't contain) and returned `ok: true` (valid `review-result.json` written), **or** a `mode` handoff was executed and `finalize-stage` returned `ok: true`; else stopped/reported
- [ ] (bash runner) ran in the foreground; user pointed at the runner log before a long call
- [ ] `driver advance` called — **even after an approving review, never skipped**; followed the reported `next_state` (the driver auto-recorded any retry findings)
- [ ] Blocking findings were left for `driver advance` to route, not hand-fixed
