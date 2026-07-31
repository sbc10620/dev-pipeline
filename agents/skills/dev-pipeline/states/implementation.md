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

- [Step 4] **Compute the implementor delta and record the manifest** (git repo). **First, confirm the baseline actually resolves** — a 40-character value alone doesn't prove this: a pruned or otherwise unresolvable object (e.g. from a `git gc` a `build_instruction` happened to run) still looks like a valid hash but is unusable:
  ```bash
  git -C <work_root> cat-file -t "$(cat <run_dir>/baseline-tree.txt)" 2>/dev/null
  ```
  This must print exactly `tree`. **If it does not** (the file is missing, empty, or the object no longer resolves), the baseline is unusable — use the **bare-diff fallback** for both the delta below and the revert further down (never the tree-based forms), and tell the user a path the runner staged itself may be missing from this delta.

  Given a valid baseline, write this run's delta (modified/deleted tracked + new untracked), one `work_root`-relative path per line, straight to a scratch file — **never through a shell variable**: bash and zsh disagree on whether an unquoted variable expansion word-splits (a real incident: a multi-path delta collapsed into one manifest line under a shell that didn't split it, silently dropping the `done` commit — see CHANGELOG 7.4.0), so route it through the driver's `--changed-file` instead of `--changed <path1> <path2> ...`. Compute the tracked half as its **own command** first, not piped straight into the union below — a pipeline's exit status is only its last command's, so a failed `diff` inside one would otherwise vanish silently, leaving a truncated (untracked-only) delta with no error:
  ```bash
  git -C <work_root> -c core.quotePath=false diff "$(cat <run_dir>/baseline-tree.txt)" --name-only --relative > <iter_dir>/tracked-delta.txt
  ```
  **Check this command's own exit status too** — non-zero means treat it exactly like an unusable baseline above (fall back), even though `cat-file -t` said `tree` moments earlier. On success, union it with untracked files into the final delta:
  ```bash
  { cat <iter_dir>/tracked-delta.txt; \
    git -C <work_root> -c core.quotePath=false ls-files --others --exclude-standard; } | sort -u > <iter_dir>/changed-paths.txt
  ```
  (Bare-diff fallback, used whenever the baseline was invalid: `git -C <work_root> -c core.quotePath=false diff --name-only --relative > <iter_dir>/tracked-delta.txt`, then the same union step.) The tree-ish argument (no `--cached`) is what makes the normal path **independent of what is currently staged**; `ls-files --others` is still required alongside either form because no diff ever lists a file that was never added to the index.

  **Empty-delta guard** (skip if [Step 3] found a `blocked` status): an empty file means the role did not run — re-execute [Step 2] once, stating that nothing was produced; if still empty, stop and report (the handoff equivalent of `all_runners_failed`).
  - **Boundary check — only when `tdd_mode` is true.** The implementor must not have touched test files. Pass the file directly:
    ```bash
    python3 <driver_path> check-boundary --run <run_dir> --role implementation --changed-file <iter_dir>/changed-paths.txt
    ```
    - `ok: true` → proceed (relay any `warnings` to the user — a path containing embedded whitespace, which may mean several paths got concatenated; not fatal, just worth a look).
    - `ok: false`, `reason: "touched_tests"` → **revert the same way you validated the baseline above.** If the baseline was valid, revert against that tree, not the index — the implementor may have staged the violation, which makes a bare `git checkout -- <p>` a no-op (it would restore the violating, already-staged content). For each `violating` path `<p>`, **check whether it exists in the baseline tree before deciding how to revert — never rely on `checkout`'s exit code alone.** A `checkout` can fail for reasons other than "created this turn" (e.g. a transient error), and treating any failure as license to delete is exactly what caused a real incident (CHANGELOG 7.5.2/7.5.3) — this recipe never deletes based on a failure, only on a confirmed absence:
      ```bash
      if git -C <work_root> cat-file -e "$(cat <run_dir>/baseline-tree.txt):<p>" 2>/dev/null; then
        git -C <work_root> checkout "$(cat <run_dir>/baseline-tree.txt)" -- "<p>"
      else
        git -C <work_root> rm -q -f --cached -- "<p>" 2>/dev/null
        rm -f "<work_root>/<p>"
      fi
      ```
      The `else` branch fires for a path confirmed absent from the baseline tree — most commonly one the implementor both created and staged inside the turn. **If you instead used the bare-diff fallback above** (baseline invalid), revert with the matching index-relative recipe instead — `git checkout -- "<p>"` for a tracked path, `rm -f "<work_root>/<p>"` for an untracked one — never the tree-based form above, since there is no valid baseline tree to check against. Then re-run [Step 2] **once**. Re-run the delta computation above (overwriting `<iter_dir>/changed-paths.txt`, including the baseline-validity check) + check-boundary. If still `touched_tests`, stop and report.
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
- [ ] (bash runner) ran in the **foreground** and waited rather than backgrounding + polling (background only on [SKILL §Role Execution](../SKILL.md#-role-execution)'s exceptions); for a long call, pointed the user at `<iter_dir>/implementor-runner.log` before launching
- [ ] Checked the result-status file BEFORE the empty-delta guard; a `blocked` status was relayed to the user with their decision on how to proceed, and never triggered a spurious re-execute
- [ ] Empty-delta guard applied when no `blocked` status was found
- [ ] (TDD) boundary check passed (or single re-run performed); any `warnings` relayed
- [ ] Baseline validated with `cat-file -t` (not just "is it 40 characters") before use; delta computed against the baseline tree (checking the `diff` command's own exit status) — or the documented bare-diff fallback, with a warning, if the baseline was invalid — and written to `<iter_dir>/changed-paths.txt`, passed via `--changed-file` (never a shell variable); a revert (if any) used the matching form (tree-based with an existence check, or index-relative on the fallback) and never deleted based on a `checkout` failure alone; manifest recorded with the final delta
- [ ] `driver advance` called; followed the reported `next_state`
