# STATE: test_implementation  (TDD only)

**Goal:** Run the test-author runner to write tests from the contract, enforce the role boundary, record the manifest, advance.

The advance that landed here echoed `directive: run_test_implementor`, `iter_dir`, `tdd_mode`, and **`work_root`**. The driver persisted the test author's context (`contract_path`, `focus`, `framework_instruction`, `test_paths`, and — on a re-entry — the red-not-confirmed note, the reviewer findings, or the implementor's concern that the tests contradict the contract) to `<iter_dir>/stage-input.json`. **All git commands below run against `work_root`, not `project_root`** — identical under a normal run, but `work_root` is the isolated worktree checkout under `--worktree` (see `states/init.md`).

- [Step 1] **Stage a boundary/manifest baseline** (git repo only — `git rev-parse --git-dir`). This snapshots the "before" state as a **tree object** so [Step 4] sees only the test author's changes — **the tree, not the index, is the baseline**: a diff against it still catches a path re-staged with its own `git add`, which a bare index-vs-working-tree diff cannot see at all (see AGENTS.md's Change manifest section, 7.5.1). If not a git repo, skip the boundary guard in [Step 4] and note to the user it cannot be enforced.
  ```bash
  cd <work_root> && git add -A && git write-tree > <run_dir>/baseline-tree.txt
  ```
  **Check this command's own exit status, not just the file's contents.** A failed `git add -A` (e.g. an unreadable file) makes `&&` short-circuit before the redirect, so `git write-tree` never runs — a stale 40-character hash from a *previous* entry survives untouched and looks just as valid as a fresh one. If the exit status is non-zero, **stop and report** rather than proceeding to [Step 2] with a stale or absent baseline. **Never re-run this step once [Step 2] has run** — it would re-baseline over the test author's own output and erase the delta.

- [Step 2] **Run the test author:**
  ```bash
  python3 <driver_path> run-stage --run <run_dir> --role test_implementor --stage-input <iter_dir>/stage-input.json
  ```
  The runner writes tests only (its configured tool envelope has no Bash; the driver enforces the prompt) and its (now-mandatory since 6.6.0) status JSON to the exact path the output directive gave it. For a bash runner, **run this in the foreground and wait for it to return** — the recommended default per [SKILL §Role Execution](../SKILL.md#-role-execution); backgrounding it means polling it, which costs an orchestrator turn per check and buys nothing. **Before launching**, raise your host's own command cap for the call and — for a call you expect to take a while — point the user at `<iter_dir>/test_implementor-runner.log` (streamed live) to `tail -f`. Background it only on that section's exceptions (a host cap too low for this runner, a user asking to be kept posted, a prior killed attempt); if a foreground call is killed you get no `run-stage` JSON at all — handle it per that section, never by inventing a result. Read the JSON:
  - **`mode` is `main-session`/`subagent`** → execute the test author per [SKILL §Role Execution](../SKILL.md#-role-execution) (file role: the executor writes tests and its status JSON; then `driver finalize-stage` validates it) — do not stop here. Once `finalize-stage` returns `ok: true` you are the orchestrator again (SKILL §Role Execution): continue with the rest of this state — [Step 3]'s result-status check runs first, then [Step 4]'s empty-delta guard catches a no-op.
  - `ok: true` → a valid status JSON was produced; proceed to [Step 3] (result-status check), then [Step 4].
  - `ok: false` → every runner failed to produce a valid result; stop and report the `attempts` (since 6.6.0 this now also covers a runner that wrote tests but failed to produce a valid status JSON, not just a nonzero exit).

- [Step 3] **Check the test author's result status — FIRST, before the empty-delta guard in [Step 4].** This file is mandatory since 6.6.0: `run-stage`/`finalize-stage` already validated it before reporting `ok: true` above, so by the time you reach this step it is guaranteed to exist and be schema-valid — read it directly with no separate validation call (same procedure as `states/implementation.md`'s equivalent step). **`status: "blocked"`**: deliberate outcome — **skip [Step 4]'s empty-delta guard entirely, but still run the rest of Step 4 (baseline validation, boundary check, manifest) on whatever partial delta exists** before advancing (this covers two distinct cases per `dp-test-implementor.md`: an AC the test author could not test at all (Rule 11, `blocked_on: "contract"`), or — on a repair pass — tests it verified correct while the production code is the gap (Rule 12, `blocked_on: "implementation"`)); skipping the boundary/manifest step would let a partial out-of-bounds edit pass unchecked or miss the commit/review scope entirely. Relay `summary`/`concern` to the user as-is ("The test author reported a blocking concern: `<concern>`. On a repair pass, `blocked_on: "implementation"` makes the driver route to the implementor to fix the production code; otherwise this may mean the plan needs revision." — the schema now requires `concern` and `blocked_on` to both be present whenever `status` is `blocked`, so `concern` is always available here), and ask whether to stop for plan revision or continue anyway. If continuing, run Step 4 as above, then call `driver advance` — the driver's [Step 5] `advance` decides the destination from `blocked_on` (do **not** route it yourself). **`status: "implemented"`**: proceed to [Step 4]'s empty-delta check as usual.

- [Step 4] **Boundary check + manifest** (skip if not a git repo). **First, confirm the baseline actually resolves** — a 40-character value alone doesn't prove this: a pruned or otherwise unresolvable object (e.g. from a `git gc` some tool happened to run) still looks like a valid hash but is unusable:
  ```bash
  git -C <work_root> cat-file -t "$(cat <run_dir>/baseline-tree.txt)" 2>/dev/null
  ```
  This must print exactly `tree`. **If it does not** (the file is missing, empty, or the object no longer resolves), the baseline is unusable — use the **bare-diff fallback** for both the delta below and the revert further down (never the tree-based forms), and tell the user a path the runner staged itself may be missing from this delta.

  Given a valid baseline, write the delta (one `work_root`-relative path per line) straight to a scratch file — **never through a shell variable** (bash and zsh disagree on unquoted word-splitting; route multi-path lists through `--changed-file`, never `--changed <path1> <path2> ...` built from a variable — see CHANGELOG 7.4.0). Compute the tracked half as its **own command** first, not piped straight into the union below — a pipeline's exit status is only its last command's, so a failed `diff` inside one would otherwise vanish silently, leaving a truncated (untracked-only) delta with no error:
  ```bash
  git -C <work_root> -c core.quotePath=false diff "$(cat <run_dir>/baseline-tree.txt)" --name-only --relative > <iter_dir>/tracked-delta.txt
  ```
  **Check this command's own exit status too** — non-zero means treat it exactly like an unusable baseline above (fall back), even though `cat-file -t` said `tree` moments earlier. On success, union it with untracked files into the final delta:
  ```bash
  { cat <iter_dir>/tracked-delta.txt; \
    git -C <work_root> -c core.quotePath=false ls-files --others --exclude-standard; } | sort -u > <iter_dir>/changed-paths.txt
  ```
  (Bare-diff fallback, used whenever the baseline was invalid: `git -C <work_root> -c core.quotePath=false diff --name-only --relative > <iter_dir>/tracked-delta.txt`, then the same union step.) The tree-ish argument (no `--cached`) is what makes the normal path **independent of what is currently staged**; `ls-files --others` is still required alongside either form because no diff ever lists a file that was never added to the index.

  **Empty-delta guard** (skip if [Step 3] found a `blocked` status): an empty file means the author made no change — re-run [Step 2] once asking for actual tests; if still empty, stop and report. Once the guard has passed (or was skipped for a `blocked` status), pass the file to check-boundary:
  ```bash
  python3 <driver_path> check-boundary --run <run_dir> --role test_implementation --changed-file <iter_dir>/changed-paths.txt
  ```
  Parse the JSON (relay any `warnings` to the user regardless of outcome — a path containing embedded whitespace, not fatal, just worth a look):
  - `ok: true` → record the manifest with the final delta, then [Step 5]:
    ```bash
    python3 <driver_path> record-changes --run <run_dir> --changed-file <iter_dir>/changed-paths.txt
    ```
  - `ok: false`, `reason: "no_match"` → **stop**. `test_paths` is likely misconfigured for this layout; report the message and ask the user to fix `llm.test_implementor.test_paths`. Do not loop.
  - `ok: false`, `reason: "out_of_bounds"` → **revert the same way you validated the baseline above.** If the baseline was valid, revert against that tree, not the index — the author may have staged the violation, which makes a bare `git checkout -- <p>` a no-op (it would restore the violating, already-staged content). For each `violating` path `<p>`, **check whether it exists in the baseline tree before deciding how to revert — never rely on `checkout`'s exit code alone.** A `checkout` can fail for reasons other than "created this turn" (e.g. a transient error), and treating any failure as license to delete is exactly what caused a real incident (CHANGELOG 7.5.2/7.5.3) — this recipe never deletes based on a failure, only on a confirmed absence:
    ```bash
    if git -C <work_root> cat-file -e "$(cat <run_dir>/baseline-tree.txt):<p>" 2>/dev/null; then
      git -C <work_root> checkout "$(cat <run_dir>/baseline-tree.txt)" -- "<p>"
    else
      git -C <work_root> rm -q -f --cached -- "<p>" 2>/dev/null
      rm -f "<work_root>/<p>"
    fi
    ```
    The `else` branch fires for a path confirmed absent from the baseline tree — most commonly one both created and staged inside the turn. **If you instead used the bare-diff fallback above** (baseline invalid), revert with the matching index-relative recipe instead — `git checkout -- "<p>"` for a tracked path, `rm -f "<work_root>/<p>"` for an untracked one — never the tree-based form above, since there is no valid baseline tree to check against. Then re-run [Step 2] **once** (overwriting `<iter_dir>/changed-paths.txt` via the delta computation above, including the baseline-validity check), re-check. If still `out_of_bounds`, stop and report.

- [Step 5] Call driver advance:
  ```bash
  python3 <driver_path> advance --run <run_dir>
  ```
  Then follow `states/<next_state>.md` (`red_test` in the red phase, `implementation` on a repair pass when the test author reported `status: "blocked"` + `blocked_on: "implementation"` (tests verified correct, production code is the gap), or `test` on any other repair pass).

**Checklist:**
- [ ] Baseline staged **and its tree hash written** to `<run_dir>/baseline-tree.txt` before run-stage (git repos); never re-taken afterwards
- [ ] `run-stage --role test_implementor` returned `ok: true`, **or** a `mode` handoff was executed and `finalize-stage` returned `ok: true`
- [ ] (bash runner) ran in the **foreground** and waited rather than backgrounding + polling (background only on [SKILL §Role Execution](../SKILL.md#-role-execution)'s exceptions); for a long call, pointed the user at `<iter_dir>/test_implementor-runner.log` before launching
- [ ] Checked the result-status file BEFORE the empty-delta guard; a `blocked` status was relayed to the user with their decision on how to proceed, and never triggered a spurious re-execute nor a manual route (the driver's `advance` picks the destination from `blocked_on`)
- [ ] Empty-delta guard applied when no `blocked` status was found
- [ ] Baseline validated with `cat-file -t` (not just "is it 40 characters") before use; delta computed against the baseline tree (checking the `diff` command's own exit status) — or the documented bare-diff fallback, with a warning, if the baseline was invalid — and written to `<iter_dir>/changed-paths.txt`, passed via `--changed-file` (never a shell variable); a revert (if any) used the matching form (tree-based with an existence check, or index-relative on the fallback) and never deleted based on a `checkout` failure alone; boundary check passed (or misconfig reported / single re-run performed); any `warnings` relayed; manifest recorded
- [ ] `driver advance` called; followed the reported `next_state`
