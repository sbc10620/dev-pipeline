# STATE: implementation

**Goal:** Run the implementor runner to write (and build-check) production code, enforce the role boundary (TDD), record the manifest, advance.

The advance that landed here echoed `directive: run_implementor`, `iter_dir`, `tdd_mode`, and **`work_root`**. The driver persisted the implementor's full context (`contract_path`, `design_instruction`, `build_instruction`, `test_paths`, retry/failure context — including, when the test author rerouted here with `blocked_on: "implementation"`, its `note` that the tests were verified correct and the production code is the gap) to `<iter_dir>/stage-input.json` — you do not assemble any of it. **All git commands below run against `work_root`, not `project_root`** — identical under a normal run, but `work_root` is the isolated worktree checkout under `--worktree` (see `states/init.md`).

- [Step 1] **Stage a boundary/manifest baseline** when `work_root` is a git repo (`git rev-parse --git-dir`). This snapshots the "before" state as a **tree object** so [Step 4] sees only the implementor's changes — **the tree, not the index, is the baseline**: a diff against it still catches a path the implementor (or the `build_instruction` it runs via Bash) re-staged with its own `git add`, which a bare index-vs-working-tree diff cannot see at all (see AGENTS.md's Change manifest section, 7.5.1):
  ```bash
  cd <work_root> && git add -A && git write-tree > <run_dir>/baseline-tree.txt
  ```
  **Check this command's own exit status, not just the file's contents.** A failed `git add -A` (e.g. an unreadable file) makes `&&` short-circuit before the redirect, so `git write-tree` never runs — a stale 40-character hash from a *previous* entry survives untouched and looks just as valid as a fresh one. If the exit status is non-zero, **stop and report** rather than proceeding to [Step 2] with a stale or absent baseline. **Never re-run this step once [Step 2] has run** — it would re-baseline over the implementor's own output and erase the delta.

- [Step 2] **Run the implementor:**
  ```bash
  python3 <driver_path> run-stage --run <run_dir> --role implementor --stage-input <iter_dir>/stage-input.json
  ```
  The runner edits production code in `work_root`, build-checks it, and writes its (now-mandatory since 6.6.0) status JSON to the exact path the output directive gave it — this is the one permitted `.dev-pipeline/` write, alongside which the driver still enforces a bash runner's tool envelope (no test/install stages) via the configured command; you do not pass any flags. For a bash runner, prefer running this in the background and checking `<iter_dir>/implementor-runner.log` per [SKILL §Role Execution](../SKILL.md#-role-execution) if your host supports it (a quiet log there doesn't mean it's stuck — see that section for the check/relay cadence). Read the JSON:
  - **`mode` is `main-session`/`subagent`** → execute the implementor per [SKILL §Role Execution](../SKILL.md#-role-execution) (file role: the executor edits production code and writes its status JSON; then `driver finalize-stage` validates it) — do not stop here. Once `finalize-stage` returns `ok: true` you are the orchestrator again (SKILL §Role Execution): continue with the rest of this state — [Step 3]'s result-status check runs first, then [Step 4]'s empty-delta guard catches a no-op with no `blocked` status.
  - `ok: true` → a valid status JSON was produced; proceed to [Step 3] (result-status check), then [Step 4].
  - `ok: false` → every runner failed to produce a valid result; stop and report the `attempts` (since 6.6.0 this now also covers a runner that edited code but failed to produce a valid status JSON, not just a nonzero exit).

- [Step 3] **Check the implementor's result status — FIRST, before the empty-delta guard in [Step 4].** This file is mandatory since 6.6.0: `run-stage`/`finalize-stage` already validated it before reporting `ok: true` above, so by the time you reach this step it is guaranteed to exist and be schema-valid — read it directly with no separate validation call:
  - **`status: "blocked"`**: a deliberate outcome — **skip the empty-delta guard in [Step 4] entirely, but still run the rest of Step 4 (boundary check, manifest) on whatever partial delta exists** before advancing; Rule 11 explicitly allows the implementor to leave partial changes, and skipping the boundary/manifest step would let those changes silently miss the commit/review scope (or, under `--worktree`, be lost entirely when the worktree is later cleaned up) and let an out-of-bounds test edit pass unchecked. Relay `summary`/`concern` to the user prominently, **wording it by `blocked_on`** (the schema requires `concern` and `blocked_on` to both be present whenever `status` is `blocked`, so `concern` is always available here):
    - `blocked_on: "contract"`: "The implementor flagged this plan as unimplementable as written: `<concern>`. You may want to revise plan.md."
    - `blocked_on: "tests"`: "The implementor believes the authored tests — not the contract — are wrong: `<concern>`. Continuing will send this to the test author to verify, not directly revise the plan."
    Ask whether to (a) stop here so they can revise the plan, or (b) continue anyway (the implementor may be wrong, or a retry with different reasoning might succeed). If continuing, run Step 4 as above, then call `driver advance` — it reads this same file and decides the next state itself: TDD + `blocked_on: "tests"` routes to `test_implementation` (the implementor believes the tests, not the contract, are at fault), everything else routes to `test` as normal (do not treat this as a routing decision you make yourself, Global Rule 1 still applies).
  - **`status: "implemented"`**: proceed to [Step 4]'s empty-delta check as usual — a claimed-implemented result with an empty delta is a genuine contradiction, not a silent pass-through.

- [Step 4] **Compute the implementor delta and record the manifest** (git repo). Write this run's delta (modified/deleted tracked + new untracked), one `work_root`-relative path per line, straight to a scratch file — **never through a shell variable**: bash and zsh disagree on whether an unquoted variable expansion word-splits (a real incident: a multi-path delta collapsed into one manifest line under a shell that didn't split it, silently dropping the `done` commit — see CHANGELOG 7.4.0), so route it through the driver's `--changed-file` instead of `--changed <path1> <path2> ...`:
  ```bash
  { git -C <work_root> -c core.quotePath=false diff "$(cat <run_dir>/baseline-tree.txt)" --name-only --relative; \
    git -C <work_root> -c core.quotePath=false ls-files --others --exclude-standard; } | sort -u > <iter_dir>/changed-paths.txt
  ```
  The tree-ish argument (no `--cached`) is what makes this **independent of what is currently staged**; `ls-files --others` is still required alongside it because no diff ever lists a file that was never added to the index. If `<run_dir>/baseline-tree.txt` is missing or empty, [Step 1] did not complete — **do not run it now** (it would erase the delta): fall back to the bare `git -C <work_root> -c core.quotePath=false diff --name-only --relative` form and tell the user a path the runner staged itself may be missing from this delta.

  **Empty-delta guard** (skip if [Step 3] found a `blocked` status): an empty file means the role did not run — re-execute [Step 2] once, stating that nothing was produced; if still empty, stop and report (the handoff equivalent of `all_runners_failed`).
  - **Boundary check — only when `tdd_mode` is true.** The implementor must not have touched test files. Pass the file directly:
    ```bash
    python3 <driver_path> check-boundary --run <run_dir> --role implementation --changed-file <iter_dir>/changed-paths.txt
    ```
    - `ok: true` → proceed (relay any `warnings` to the user — a path containing embedded whitespace, which may mean several paths got concatenated; not fatal, just worth a look).
    - `ok: false`, `reason: "touched_tests"` → **revert the same way you computed the delta above.** If you diffed against the baseline tree (the normal case — Step 1 already stopped on any failure, so a valid baseline tree is guaranteed here), revert against that same tree, not the index: a bare `git checkout -- <p>` would no-op on a violation the implementor staged, restoring the violating, already-staged content. For each `violating` path `<p>`:
      ```bash
      git -C <work_root> checkout "$(cat <run_dir>/baseline-tree.txt)" -- "<p>" \
        || { git -C <work_root> rm -q -f --cached -- "<p>" 2>/dev/null; rm -f "<work_root>/<p>"; }
      ```
      The `||` branch is reached whenever `checkout` fails — most commonly a path the implementor both created and staged inside the turn, absent from the baseline tree. **If you instead used the bare-diff fallback above** (baseline file missing or empty), revert with the matching index-relative recipe instead — `git checkout -- "<p>"` for a tracked path, `rm -f "<work_root>/<p>"` for an untracked one — never the tree-based form above, since there is no valid baseline tree to check out against. Then re-run [Step 2] **once**. Re-run the print (overwriting the same file) + check-boundary. If still `touched_tests`, stop and report.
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
- [ ] Baseline staged **and its tree hash written** to `<run_dir>/baseline-tree.txt` before run-stage (git repos); never re-taken afterwards
- [ ] `run-stage --role implementor` returned `ok: true`, **or** a `mode` handoff was executed and `finalize-stage` returned `ok: true`; else stopped/reported
- [ ] (bash runner, host permitting) ran in the background with the runner log checked periodically (a quiet log is expected for some runners, not a hang); relayed to the user only when there was something new to say
- [ ] Checked the result-status file BEFORE the empty-delta guard; a `blocked` status was relayed to the user with their decision on how to proceed, and never triggered a spurious re-execute
- [ ] Empty-delta guard applied when no `blocked` status was found
- [ ] (TDD) boundary check passed (or single re-run performed); any `warnings` relayed
- [ ] Delta computed against the baseline tree (or the documented bare-diff fallback, with a warning, if the baseline file was missing) and written to `<iter_dir>/changed-paths.txt`, passed via `--changed-file` (never a shell variable); manifest recorded with the final delta
- [ ] `driver advance` called; followed the reported `next_state`
