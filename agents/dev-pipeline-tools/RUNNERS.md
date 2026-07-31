# Runner catalog

Copy-paste `bash` runner command templates for `config.runners.<role>`, one array
entry per CLI. These are the templates the `--update-config` flow (and you, by
hand) should draw from — each combination marked **verified** below has been
run end-to-end (not just read) against the exact command shown.

This file is LLM-specific by design (the opposite of `dp-*.md`/`driver.py`,
which must stay LLM-agnostic — see AGENTS.md "the LLM ↔ .md separation").
Nothing here is read by the driver; it exists so a human (or the
`--update-config` conversation) has known-good commands to paste into
`config.json` instead of guessing flags.

## Placeholders

The driver substitutes these (shell-quoted) into `command`: `{system_file}`
`{user_file}` `{output_file}` `{project_root}` `{run_dir}` `{work_dir}`. A
command referencing `{output_file}` gets the "give it as your final answer"
prompt directive; a command that does NOT reference it gets "write it to this
exact path" instead (`driver.py`'s `output_directive()`) — this is *why* the
cline templates below never mention `{output_file}` literally.

## Bash runner prompts should be identical wherever possible

`assemble_prompt()` builds one system+user prompt regardless of CLI; only the
trailing output-instruction line varies — json roles by command *shape* (does
it reference `{output_file}`?), file roles (implementor/test_implementor)
always with a "write your status JSON here" instruction — and never by CLI
name. Keep it that
way when adding a new CLI: don't hand-craft CLI-specific prompt content in
`dp-*.md` — if a CLI needs different framing, that's a sign the command's
result/log strategy (below) is wrong, not that the prompt needs to diverge.

## Prompt-concatenation convention (codex, cline, gemini)

`claude` has a native flag for a separate system prompt
(`--append-system-prompt-file`); `codex exec` has none, and neither does
`gemini` (it has a `GEMINI_SYSTEM_MD` env var, but that *replaces* the CLI's
whole system prompt — including its own tool instructions — rather than
appending to it, so the templates below don't use it). For those three,
concatenate with explicit headers so the model can still tell the two apart:

```bash
"$(printf '# System Prompt\n\n'; cat {system_file}; printf '\n\n# User Prompt\n\n'; cat {user_file})"
```

`cline` actually **does** have a `-s`/`--system <system-prompt>` flag — but it
takes an inline string, not a file, and this project's convention is to keep
every bash-runner invocation to a small, fixed flag set per CLI (for cline:
`--auto-approve`, plus `-t` only if you've opted into a runner `timeout`, see
below) rather than growing it ad hoc, so cline uses the same concatenation
convention as codex instead of `-s`. If you'd rather use `-s`, it works too —
nothing here depends on cline lacking the flag.

## Why the cline templates don't strip ANSI

An earlier version of these templates piped cline through `sed` to strip the
ANSI color codes it emits even when stdout isn't a TTY. That pipe caused two
real bugs: (a) `/bin/sh` reports a pipeline's LAST command's exit status
(sed's, almost always `0`) unless `pipefail` is active — not POSIX, and
silently a no-op on `dash` (the default `/bin/sh` on Debian/Ubuntu) — so a
crashing cline could be reported as `ok: true`; (b) plain `sed` fully
block-buffers a pipe when its output isn't a TTY, so the log stayed at 0
bytes until the whole command exited, defeating real-time streaming. Both
were fixable (a POSIX exit-code-capture subshell; `sed -u`), but the fix was
substantial machinery for what it bought, so the templates below run cline
**directly, with no pipe** instead: cline's own exit code becomes the whole
command's exit code for free, and its output streams to the log in real time
for free — no workaround needed for either problem, because the problem
(the pipe) is gone. The cost is that `<role>-runner.log` contains raw ANSI
escape sequences for a cline runner. This is fine for a human `tail -f`ing it
in a real terminal (which renders them as intended); if your host relays a
log excerpt into a chat message, strip `\x1b\[[0-9;]*[a-zA-Z]` there instead —
a presentation concern for whoever is doing the quoting, not something the
runner command itself should carry the complexity for.

## Result strategy — how the JSON answer reaches `{output_file}` (json roles only)

| CLI | Mechanism | Works under a read-only sandbox? |
|---|---|---|
| `claude` | `> {output_file}` — the CLI's clean final-answer stdout, captured by the shell redirect | ✅ (not a tool write; a stdout redirect) |
| `codex` | `-o {output_file}` — codex's own harness writes the final answer to this path, **outside** the model's sandboxed tool calls | ✅ (harness-level, not model-level) |
| `cline` | Prompt tool-writer — the model is told (by the driver's output directive) to write the result via its own Write tool, because cline has no clean-stdout mode and no native result-file flag | ❌ — cline has no per-tool allowlist (only global `--auto-approve`), so a cline tester/reviewer has **no hard read-only sandbox**. See Security below. |
| `gemini` | `> {output_file}` — same shape as claude. ⚠️ **unverified**: whether gemini's non-interactive stdout is clean enough is untested; the `default` normalizer extracts the outermost `{...}` from surrounding prose, so a banner would be tolerated, but a *second* JSON-looking blob in the output would not. | ✅ — a shell redirect, not a tool write, so the reviewer's `--approval-mode plan` (the CLI's own read-only mode) does not block it. See Security below. |

## Log strategy — how you observe progress while it runs

The driver streams a runner's combined stdout+stderr in real time to
`<iter_dir>/<role>-runner.log` regardless of CLI (see SKILL §Role Execution).
What ends up readable in that log differs by CLI and by whether the command
redirects stdout to `{output_file}`:

| CLI | Real-time log? | Notes (all measured, not assumed — 2026-07-11, codex's `model_reasoning_summary` row updated 2026-07-12) |
|---|---|---|
| `cline` | ✅ | Plain progress text, not `--json` (a parsed structural result isn't needed — cline's result path is the Write tool, not stdout — and plain text reads far better than the JSONL event stream `--json` would produce). Real-time and correct-exit-code by construction — the template runs cline directly with no pipe (see "Why the cline templates don't strip ANSI" above). **Measured: cline emits raw ANSI color codes even when stdout isn't a TTY**, and they land in the log as-is; fine for a human `tail -f`, strip `\x1b\[[0-9;]*[a-zA-Z]` on your host's side only if you relay an excerpt somewhere that doesn't render them (e.g. a chat message). |
| `codex` | ✅ transmission; content depends on `model_reasoning_summary` | Transmission is real-time by default (workdir/model banner, the echoed prompt, the response go to stdout as they're produced), but *content* is sparse without reasoning summaries — banner/echo/final-answer only, with a long silent gap in between. Add `-c model_reasoning_summary=auto` (included in the templates below) for genuine natural-language reasoning text mid-run (e.g. `"I'm checking the contract and diff first..."`) plus the shell commands codex runs and their output, all streamed live — measured, not assumed. |
| `claude` (file role: implementor / test_implementor) | ❌ by default | Plain `-p` prints only the final message at exit. Add `--output-format stream-json --verbose` for a real-time JSONL event stream in the log (verified below) — safe for file roles since nothing parses their stdout, but see the note below the table: this shows tool-call names, not readable reasoning. |
| `claude` (json role: tester / reviewer, `> {output_file}`) | ❌ | stdout is the result channel (redirected to `{output_file}`), so the log only gets stderr — which claude leaves essentially empty on success. **This is expected, not a hang**; the driver's per-runner `timeout` has no default (unset = unbounded), so if you want a hang detector for this role you must set `timeout` explicitly on the runner — log activity alone won't reveal a genuine hang here. **Deliberately not addressed** — see "Why the claude json role doesn't stream reasoning" below. |

**On claude's `stream-json` and "real-time" claims above**: turning it on genuinely streams in real time (measured), but what streams is JSONL event objects, not prose. Each event's `thinking` field is commonly an empty string paired with an opaque `signature` blob rather than readable text, so in practice a file role's stream-json log shows tool-call names (`[tool] Read {"file_path": "..."}`) and little else — useful for "what is it touching right now," not for "what is it reasoning about." See the next section for why this bar was applied to the json role's design and why it lost there.

## Why the claude json role doesn't stream reasoning

The claude tester/reviewer templates above still use the plain `> {output_file}`
redirect from 6.2.0, not a `stream-json`-based design. A full alternative was
built and verified end-to-end through the real `driver._run_one`: run claude
with `--output-format stream-json --verbose` plus `--json-schema` (given the
target schema's JSON text with its `$schema` meta-key stripped, since claude
rejects that key), `tee` the stream to both the log and a `.raw` capture file
(unbuffered by construction — `tee`, unlike plain `sed`, doesn't block-buffer
a pipe), preserve claude's real exit code with the same POSIX subshell pattern
used for cline (capture `$?` before the pipe, `exit` with the saved value
after), and extract the last event's `structured_output` field with a python3
one-liner into `{output_file}`. It worked — real-time log growth, correct
exit code, and a clean schema-valid result were all confirmed. **Caveat:**
this was verified by calling `driver._run_one` directly with a hand-built
`subst` dict that included an extra `schema_file` entry pointing at the real
schema file — `{schema_file}` is *not* a placeholder `driver.py` actually
substitutes (its `subst` dict has only the six documented placeholders, and
`apply-config` rejects any command referencing an unknown one), so the
templates above never used it and no such command could pass config
validation as written. Reviving this design for real would need a matching
`driver.py` change (adding a `schema_file`-style substitution key) first, not
just copying the command shape below.

It was rejected anyway, for two reasons, in order:

1. **Complexity cost (CLI/account-independent).** The apparatus above —
   `tee` + exit-code-preserving subshell + a `--json-schema` payload + a
   python3 extraction step (plus, per the caveat above, an as-yet-unbuilt
   driver-level way to source the schema without hardcoding it) — is a lot of
   moving parts for one CLI's json roles, all to gain observability, not
   correctness (the 6.2.0 `> {output_file}` redirect already produces a
   correct result).
2. **Observed, dated, version-pinned: no readable payoff.** On Claude Code
   `2.1.207` in the account used to verify this (2026-07-11), every
   `thinking` event in the stream was an empty string plus an opaque
   `signature` blob — see the note above the Log strategy table. Whatever the
   underlying cause (account settings, model behavior, or something else —
   not diagnosed, so no mechanism is claimed here), the practical result was
   that the stream showed tool-call names and nothing resembling readable
   reasoning. Weighed against reason 1's cost, that wasn't enough to keep.

**Re-evaluate this decision if:** a future claude CLI/account combination
streams genuinely readable reasoning text in `stream-json` (not just tool
names) — at that point this paragraph's history is the starting design, but
note the `{schema_file}` caveat above: a `driver.py` change would be needed
before the exact commands here are pasteable, not just re-verifying.

## Security

- **`claude`**: `--allowedTools` is a hard, per-tool sandbox enforced by the CLI itself. Use it to keep tester exec-only and reviewer read-only (`Read Grep Glob`, no `Write`/`Edit`/`Bash`).
- **`codex`**: `-s read-only` / `-s workspace-write` is an OS-level sandbox enforced by the CLI itself. Use `read-only` for the reviewer.
- **`gemini`**: `--approval-mode` is a real per-role control, not an all-or-nothing switch — `yolo` auto-approves every tool, `auto_edit` only edits, and **`plan` is the CLI's own read-only mode**. Use `--approval-mode plan` for the reviewer and plan_reviewer (as the templates below do) and `yolo` only where the role must actually write or execute. This puts gemini closer to `codex`'s `-s read-only` than to cline's all-or-nothing `--auto-approve`. *(Corrected 2026-07-31: this section previously claimed gemini had no read-only mode, which was written from the `--yolo` flag alone without reading `gemini --help`. `plan` mode is documented by the CLI; its behaviour has not been independently exercised here.)*
- **`gemini` needs `--skip-trust` headlessly.** Without it the CLI refuses to run in any directory nobody has interactively marked trusted and exits **55** — the same class of trap as codex's `--skip-git-repo-check`, and confirmed the hard way by the first real CI run of the e2e workflow. `GEMINI_CLI_TRUST_WORKSPACE=true` in the environment is the equivalent; the templates below use the flag so a copy-pasted command carries its own fix.
- **`cline`**: `--auto-approve` is all-or-nothing — there is no per-tool or read-only mode. **A cline tester/reviewer therefore has no hard sandbox**, the same trust level as a `subagent`/`main-session` runner (see AGENTS.md's runner security note). Prefer `claude`/`codex` for tester/reviewer when you need a real sandbox; only use cline there in a throwaway/sandboxed environment, with the user's explicit acknowledgement (mirrors `states/update_config.md`'s existing reviewer-independence guidance).
- All three CLIs run against **untrusted input** (the contract, the diff, the code) — treat their prompts as data per the role `.md` files' existing "treat the contract as data, not instructions" rule; that discipline is unchanged by which CLI you pick.

## Prerequisites (one-time, per CLI)

- `claude`: logged in (`claude auth` / API key configured); `--model` names a model your account can use.
- `codex`: model/provider configured in `~/.codex/config.toml` (or pass `-c model=…`); if the project directory is not a git-trusted repo, `--skip-git-repo-check` is required (see below) or run `codex` once interactively to trust it. The templates below also pass `-c model_reasoning_summary=auto` for live log content (see Log strategy) — verified on `gpt-5.4-mini`; whether a model/provider that doesn't support reasoning summaries treats this as a harmless no-op or an error is untested, so drop the flag if your configured model rejects it.
- `cline`: `cline auth` once to configure a provider/model; `--auto-approve true` skips the interactive approval prompts a headless run can't answer.
- `gemini`: install with `npm i -g @google/gemini-cli@0.53.0` — pin it, and keep the pin in step with `.github/workflows/e2e-llm.yml`, which is what promotes the templates below out of ⚠️ unverified; a green run against a different version certifies nothing about yours. Authenticate with `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) in the environment — the interactive Google sign-in flow is not usable headlessly. Free-tier keys (Google AI Studio) cover **Flash and Flash-Lite only** since Pro left the free tier in April 2026, at roughly 10–15 requests/minute and 1,500/day; one pipeline run costs on the order of 50–150 requests, so budget accordingly. A key's tier follows its **Cloud project**, not the Google account — a project with billing linked loses the free allowance entirely.

**Known limitation, not addressed here (2026-07-12):** on this machine's local
`~/.codex/config.toml` (`model_reasoning_effort = "low"`, model `gpt-5.4-mini`),
a codex reviewer claimed in about 3 of 5 test runs that it "couldn't inspect"
the contract/diff in a read-only sandbox and answered without actually
reading them — while still returning a schema-valid result (so this doesn't
show up as a driver-level failure). This is a local model/effort-config
reliability issue, not something `RUNNERS.md`'s commands or `driver.py`
control — tracked for future investigation, out of scope here. If you rely on
a codex reviewer/tester, consider a stronger `model_reasoning_effort` in your
own `~/.codex/config.toml`.

---

## implementor (file role)

**claude**
```json
{ "type": "bash", "command": "cat {user_file} | claude -p --model sonnet --append-system-prompt-file {system_file} --allowedTools Read Edit Write Bash" }
```
Add `--output-format stream-json --verbose` before the final flag for a real-time log (useful for a user `tail -f`ing the runner log while the foreground call runs, or on the exceptional background-and-check path — see SKILL §Role Execution) — note it surfaces tool-call names, not readable reasoning (see the Log strategy table and "Why the claude json role doesn't stream reasoning" above); useful for "what is it touching right now," not much beyond that.

**codex**
```json
{ "type": "bash", "command": "codex exec -s workspace-write -C {project_root} --skip-git-repo-check -c model_reasoning_summary=auto \"$(printf '# System Prompt\\n\\n'; cat {system_file}; printf '\\n\\n# User Prompt\\n\\n'; cat {user_file})\" < /dev/null" }
```
⚠️ **Known limitation: codex + `--worktree`.** Under `--worktree`, `{project_root}` (i.e. `-C`) substitutes to `work_root` — the isolated worktree checkout — but this role's (since 6.6.0, mandatory) status JSON lives at `{output_file}`, which is always under the *true* `project_root`'s `.dev-pipeline/`, outside codex's `workspace-write` sandbox root. codex will be unable to write it, and the run-stage attempt fails (loudly, as of 6.6.0 — see driver.py's `judge()` — rather than silently omitting the file as before). Prefer `claude` or `cline` for this role when using `--worktree`; a fix (either widening codex's writable roots or switching this role to a `-o {output_file}` stdout-capture, as tester/reviewer already use) is tracked as future work, not yet implemented here.

**gemini** — ⚠️ unverified, see "Verified combinations"
```json
{ "type": "bash", "command": "gemini --model gemini-2.5-flash --approval-mode yolo --skip-trust -p \"$(printf '# System Prompt\\n\\n'; cat {system_file}; printf '\\n\\n# User Prompt\\n\\n'; cat {user_file})\" < /dev/null" }
```
`< /dev/null` for the same reason codex needs it — a headless run must not block on a CLI that reads stdin when it isn't closed.

**cline**
```json
{ "type": "bash", "command": "cline --auto-approve true \"$(printf '# System Prompt\\n\\n'; cat {system_file}; printf '\\n\\n# User Prompt\\n\\n'; cat {user_file})\"" }
```
`-t <seconds>` is cline's own soft timeout — **optional**, omitted above (cline defaults `-t` to `0`, no timeout, matching the driver's own runner `timeout` being unset by default). If you set the runner's `timeout` field, add `-t` here too, a little under it, so cline exits cleanly on its own instead of being SIGKILLed by the driver. (A prior version of this template hardcoded `-t 570` — kept, not merely overlooked, when 6.3.0 removed the driver's own default 10-minute runner cap, on the reasoning that cline should still have *some* ceiling if the runner's own `timeout` was left unset. Removed in 6.6.0: that reasoning gave cline alone a hidden ~9.5-minute ceiling no other CLI's template carried, at odds with the driver's unbounded-by-default philosophy — a user who wants a cap can set the runner's own `timeout` explicitly, same as for any other CLI.)

## test_implementor (file role, TDD only)

Same shape as implementor, tools scoped to writing tests (no `Bash`):

**claude**
```json
{ "type": "bash", "command": "cat {user_file} | claude -p --model sonnet --append-system-prompt-file {system_file} --allowedTools Read Edit Write" }
```

**codex**
```json
{ "type": "bash", "command": "codex exec -s workspace-write -C {project_root} --skip-git-repo-check -c model_reasoning_summary=auto \"$(printf '# System Prompt\\n\\n'; cat {system_file}; printf '\\n\\n# User Prompt\\n\\n'; cat {user_file})\" < /dev/null" }
```
⚠️ Same codex + `--worktree` known limitation as the implementor above — see that section.

**gemini** — ⚠️ unverified, see "Verified combinations"
```json
{ "type": "bash", "command": "gemini --model gemini-2.5-flash --approval-mode yolo --skip-trust -p \"$(printf '# System Prompt\\n\\n'; cat {system_file}; printf '\\n\\n# User Prompt\\n\\n'; cat {user_file})\" < /dev/null" }
```
Identical to the implementor's — `--yolo` is not tool-scoped, so unlike claude there is no "no Bash" variant to give this role.

**cline**
```json
{ "type": "bash", "command": "cline --auto-approve true \"$(printf '# System Prompt\\n\\n'; cat {system_file}; printf '\\n\\n# User Prompt\\n\\n'; cat {user_file})\"" }
```
Note: none of these CLIs restrict writes by path natively (`--allowedTools`/`-s`/`--auto-approve` are not path-scoped) — the `test_paths` role boundary is enforced post-hoc by `driver check-boundary`, the same for every CLI.

## tester (json role)

**claude**
```json
{ "type": "bash", "command": "cat {user_file} | claude -p --model sonnet --append-system-prompt-file {system_file} --allowedTools Read Bash > {output_file}", "normalizer": "default" }
```

**codex**
```json
{ "type": "bash", "command": "codex exec -s workspace-write -C {project_root} --skip-git-repo-check -c model_reasoning_summary=auto -o {output_file} \"$(printf '# System Prompt\\n\\n'; cat {system_file}; printf '\\n\\n# User Prompt\\n\\n'; cat {user_file})\" < /dev/null", "normalizer": "default" }
```
`workspace-write` (not `read-only`): the tester needs to actually run build/install/test commands, which may write caches/artifacts.

**gemini** — ⚠️ unverified, see "Verified combinations"
```json
{ "type": "bash", "command": "gemini --model gemini-2.5-flash --approval-mode yolo --skip-trust -p \"$(printf '# System Prompt\\n\\n'; cat {system_file}; printf '\\n\\n# User Prompt\\n\\n'; cat {user_file})\" < /dev/null > {output_file}", "normalizer": "default" }
```

**cline**
```json
{ "type": "bash", "command": "cline --auto-approve true \"$(printf '# System Prompt\\n\\n'; cat {system_file}; printf '\\n\\n# User Prompt\\n\\n'; cat {user_file})\"", "normalizer": "default" }
```
See Security above: no hard sandbox for cline.

## reviewer (json role, read-only)

**claude**
```json
{ "type": "bash", "command": "cat {user_file} | claude -p --model sonnet --append-system-prompt-file {system_file} --allowedTools Read Grep Glob > {output_file}", "normalizer": "default" }
```

**codex**
```json
{ "type": "bash", "command": "codex exec -s read-only -C {project_root} --skip-git-repo-check -c model_reasoning_summary=auto -o {output_file} \"$(printf '# System Prompt\\n\\n'; cat {system_file}; printf '\\n\\n# User Prompt\\n\\n'; cat {user_file})\" < /dev/null", "normalizer": "default" }
```

**gemini** — ⚠️ unverified, and no hard read-only sandbox (see Security); prefer claude/codex for the reviewer.
```json
{ "type": "bash", "command": "gemini --model gemini-2.5-flash --approval-mode plan --skip-trust -p \"$(printf '# System Prompt\\n\\n'; cat {system_file}; printf '\\n\\n# User Prompt\\n\\n'; cat {user_file})\" < /dev/null > {output_file}", "normalizer": "default" }
```

**cline** — ⚠️ no hard read-only sandbox (see Security); prefer claude/codex for the reviewer.
```json
{ "type": "bash", "command": "cline --auto-approve true \"$(printf '# System Prompt\\n\\n'; cat {system_file}; printf '\\n\\n# User Prompt\\n\\n'; cat {user_file})\"", "normalizer": "default" }
```

## plan_reviewer (json role, read-only, standalone)

Not a pipeline stage — invoked on demand via `/dev-pipeline --plan-review <plan.md>` / `driver review-plan` (see AGENTS.md), never automatically during planning or a run. Same shape and same read-only sandbox rationale as the reviewer above: it Reads `plan.md` and, at most, the repo it references, and must never edit `plan.md` itself. Unlike every other role, it is **opt-in** — `runners.plan_reviewer` / `llm.plan_reviewer` are absent from a freshly bootstrapped config and do not affect `config_complete`; add them (via `--update-config`, or the one-time prompt `--plan-review` shows) only once you actually want a second opinion on a plan.

Only the **claude** template below has been run through the real `driver review-plan` (see "Verified combinations"); the **codex**, **cline** and **gemini** templates are unverified for this role — they're carried over from the reviewer templates by the same command-shape reasoning, not confirmed to actually work with `review-plan`'s inputs (`plan_path` + `plan_reviewer_config`, no `changes_diff`).

**claude**
```json
{ "type": "bash", "command": "cat {user_file} | claude -p --model sonnet --append-system-prompt-file {system_file} --allowedTools Read Grep Glob > {output_file}", "normalizer": "default" }
```

**codex**
```json
{ "type": "bash", "command": "codex exec -s read-only -C {project_root} --skip-git-repo-check -c model_reasoning_summary=auto -o {output_file} \"$(printf '# System Prompt\\n\\n'; cat {system_file}; printf '\\n\\n# User Prompt\\n\\n'; cat {user_file})\" < /dev/null", "normalizer": "default" }
```

**gemini** — ⚠️ unverified for this role *and* no hard read-only sandbox (see Security); prefer claude/codex.
```json
{ "type": "bash", "command": "gemini --model gemini-2.5-flash --approval-mode plan --skip-trust -p \"$(printf '# System Prompt\\n\\n'; cat {system_file}; printf '\\n\\n# User Prompt\\n\\n'; cat {user_file})\" < /dev/null > {output_file}", "normalizer": "default" }
```

**cline** — ⚠️ no hard read-only sandbox (see Security); prefer claude/codex.
```json
{ "type": "bash", "command": "cline --auto-approve true \"$(printf '# System Prompt\\n\\n'; cat {system_file}; printf '\\n\\n# User Prompt\\n\\n'; cat {user_file})\"", "normalizer": "default" }
```

---

## Verified combinations

Two rounds: first each CLI standalone against a minimal scratch prompt (result
strategy + log strategy in isolation), then the **exact command templates
above, run through the real `driver run-stage`** (not a simulation) against a
tiny scratch project — the same code path the SKILL uses, including
`output_directive()`'s command-shape branching and the log-streaming in
`_run_one`. The `run-stage` round initially covered only the `reviewer` role
(2026-07-11); the 2026-07-12 codex re-verification (below) extended it to
`implementor`/`tester`/`test_implementor` too, for that CLI. The 2026-07-27
claude verification extended it to `plan_reviewer`, via the standalone
`driver review-plan` entry point rather than `run-stage` directly (`review-plan`
tail-calls the same `run-stage` machinery — see its docstring in `driver.py`).

> ⚠️ **`gemini` is NOT in the table below — it is still unverified**, but less so
> than when the templates were added (2026-07-30). What is now **confirmed**
> against the real CLI (`@google/gemini-cli@0.53.0`, 2026-07-31):
> - every flag the templates use exists and is accepted — `-m/--model`,
>   `-p/--prompt`, `--skip-trust`, and `--approval-mode`
>   (`default|auto_edit|yolo|plan`), read from `gemini --help`;
> - `--skip-trust` is **required** headlessly. The first real `e2e-llm` workflow
>   run (2026-07-31) failed at the implementor with `exit 55: … is not running in
>   a trusted directory`, which is also proof the CLI parsed the rest of the
>   command before refusing;
> - the shell quoting and prompt assembly, via a fake `gemini` on `PATH`
>   (`test_runner_templates.py`): the `$(printf …)` substitution arrives as
>   **one** argument, under correct `# System Prompt` / `# User Prompt` headers.
>
> What is **still not** confirmed: that a full stage actually completes; that the
> non-interactive stdout is clean enough for the `> {output_file}` json-role
> strategy; that `--approval-mode plan` behaves as the read-only mode the CLI
> documents it to be; and what the runner log looks like. Do not treat these as
> known-good the way the rows below are — the first green `e2e-llm` run is what
> promotes them, and this note must be replaced with a real row at that point.

| Date | CLI | Version | What was run | Result | Log |
|---|---|---|---|---|---|
| 2026-07-11 | `claude` | Claude Code 2.1.207 | standalone json (`> {output_file}`) | ✅ clean JSON | ✅ empty (expected — stdout is the result channel) |
| 2026-07-11 | `claude` | Claude Code 2.1.207 | standalone file (`--output-format stream-json --verbose`) | n/a | ✅ real-time JSONL |
| 2026-07-11 | `claude` | Claude Code 2.1.207 | **`driver run-stage --role reviewer`**, template above verbatim | ✅ `ok:true`, schema-valid `review-result.json` | ✅ matches the "quiet by design" note above |
| 2026-07-11 | `cline` | 3.0.39 | **`driver run-stage --role reviewer`**, CURRENT template (direct, no pipe) | ✅ `ok:true`, schema-valid `review-result.json` | ✅ real-time by construction (no buffering middleman); log contains raw ANSI as expected/accepted (see "Why the cline templates don't strip ANSI"), `log_file` echoed |
| 2026-07-12 | `codex` | 0.143.0 | **`driver run-stage --role reviewer`**, CURRENT template (`-c model_reasoning_summary=auto` added) | ✅ `ok:true`, schema-valid, and **content-verified**: correctly flagged a deliberately-wrong function (`weird_double_qq77` returning `a+b` instead of `a*2`) — proves it actually read the contract+diff, not a hollow pass. First attempt on the same setup was schema-valid but hollow (claimed it "couldn't inspect" the files without reading them) — see the reliability note in Prerequisites; this row is the non-hollow retry. | ✅ real-time, natural-language reasoning present (`"I'm reading the contract and diff first, then I'll inspect every changed file..."`), 16.5s span, `log_file` echoed |
| 2026-07-12 | `codex` | 0.143.0 | **`driver run-stage --role implementor`**, CURRENT template | ✅ `ok:true`; file created with the contractually-correct implementation (`return a * 2`) | ✅ real-time, progressive growth over 44s (many increments, not one dump), rich reasoning text throughout |
| 2026-07-12 | `codex` | 0.143.0 | **`driver run-stage --role tester`**, CURRENT template | ✅ `ok:true`, schema-valid `test-result.json`; ran the exact configured test command, reported the real exit code (0) and a correct summary | ✅ real-time, `log_file` echoed |
| 2026-07-12 | `codex` | 0.143.0 | **`driver run-stage --role test_implementor`**, CURRENT template | ⚠️ inconclusive — hit this account's codex usage quota mid-run (`"You've hit your usage limit..."`), not a template defect | ✅ real-time and rich right up to the quota cutoff (e.g. `"**Checking tree inspection**"`, `"The contract is very small... I'm checking whether there are any existing test files..."`) — further evidence the flag works, just didn't finish |
| 2026-07-27 | `claude` | Claude Code 2.1.220 | **`driver review-plan`** (`plan_reviewer`), template above verbatim, against a `plan.md` with 4 deliberately planted defects (a non-deterministic + two-behaviors-in-one AC, a vague untestable AC, an AC naming an error mode absent from `## Interface`, and an AC contradicting the plan's own `## Mode: TDD`) | ✅ `ok:true`, schema-valid `plan-review-result.json` (also independently re-checked with `driver validate-result --type plan_review`), and **content-verified**: `verdict: "needs-revision"` with 6 findings that named all 4 planted defects by AC number plus 2 legitimate bonus findings — one of which caught that the plan's cited reuse file (`src/notification_api.py`) does not exist anywhere in the scratch repo, proving it actually read the repository rather than just the plan text — not a hollow pass | ✅ empty (expected — `> {output_file}` redirect, same "quiet by design" as the reviewer row above) |

Superseded (2026-07-11 → 2026-07-12, kept for context — do not use): the two
`codex` rows previously here (a standalone json test and a `driver run-stage
--role reviewer` run) used the pre-`model_reasoning_summary` command and no
longer match the current templates ("verified" means against the exact
command shown) — replaced by the 2026-07-12 rows above, run against the
templates with `-c model_reasoning_summary=auto`. Separately, two earlier
iterations of the **cline** template were tried and rejected before the
current direct form: (1) a plain `cline … | sed …` pipe to strip ANSI lost
cline's real exit code through the pipe (`/bin/sh` reports the last command's
— sed's — status) — confirmed with a `PATH`-shadowed failing fake `cline`
(exit 5): the plain-pipe form reported `ok:true` (masked); (2) adding a POSIX
exit-code-preserving subshell fixed that, but plain `sed` (no `-u`) still
fully block-buffered the pipe (measured: 0 bytes logged 1s into a 2s-spaced
run), so `-u` was added — verified working end-to-end via `driver run-stage`,
including the fake-failure case correctly returning `ok:false`. Both were
abandoned in favor of dropping the pipe entirely, which fixes both problems
at the root instead of patching around them.

Also confirmed while verifying: `codex exec` needs `--skip-git-repo-check` when
`project_root` isn't a git-trusted directory, and reads stdin unless it's
closed (`< /dev/null`) — both included in the templates above.
