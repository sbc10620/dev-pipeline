#!/usr/bin/env python3
"""
Shell-level checks for the runner command templates in `e2e_llm.py`.

These templates are shell strings that only ever get exercised when a real LLM
CLI is on PATH — so a quoting mistake in one is invisible until the moment it
matters. This runs them against a **fake CLI** on PATH that reports what it
actually received, which verifies the parts that don't need a real model:

  * the `$(printf …)` concatenation reaches the CLI as ONE argument (a quoting
    slip would word-split the prompt into dozens);
  * the assembled prompt carries the `# System Prompt` / `# User Prompt`
    headers and both files' contents, in order.

It does NOT verify that any real CLI accepts these flags — see RUNNERS.md's
"Verified combinations" for what is and isn't confirmed there.

Run:
    python3 agents/dev-pipeline-tools/test/test_runner_templates.py
    python3 -m unittest discover -s agents/dev-pipeline-tools/test -v
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

import e2e_llm
from test_repo_consistency import SOURCE_TOOLS

RUNNERS_MD = SOURCE_TOOLS / "RUNNERS.md"
# ```json fenced blocks in RUNNERS.md, each one a single runner object.
FENCED_JSON = re.compile(r"^```json\n(\{.*?\})\n```$", re.M | re.S)

requires_sh = unittest.skipUnless(shutil.which("sh"), "sh not on PATH")

# Reports the argument count and the last argument (the prompt, for every
# template here) so the test can tell "one argument" from "word-split".
FAKE_CLI = """#!/bin/sh
echo "ARGC=$#"
eval "printf '%s' \\"\\${$#}\\""
"""


@requires_sh
class GeminiTemplateTestCase(unittest.TestCase):
    """The gemini templates use the codex/cline prompt-concatenation convention,
    which is pure shell — exactly the part that can silently break."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="dp-runner-tpl-")
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)

        bindir = self.tmp / "bin"
        bindir.mkdir()
        fake = bindir / "gemini"
        fake.write_text(FAKE_CLI)
        fake.chmod(0o755)
        self.env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}

        self.system_file = self.tmp / "system.txt"
        self.user_file = self.tmp / "user.txt"
        # Whitespace and a quote: a template that word-splits will mangle these.
        self.system_file.write_text("ROLE PROSE line one\nline two 'quoted'\n")
        self.user_file.write_text("STAGE INPUT alpha beta\n")

    def run_template(self, command):
        command = command.replace("{system_file}", str(self.system_file))
        command = command.replace("{user_file}", str(self.user_file))
        command = command.replace("{output_file}", str(self.tmp / "out.json"))
        proc = subprocess.run(["sh", "-c", command], capture_output=True,
                              text=True, env=self.env, cwd=self.tmp)
        self.assertEqual(0, proc.returncode, proc.stderr)
        return proc.stdout

    def outputs(self, role):
        """(stdout of the fake CLI, whether the template redirects it)."""
        command = e2e_llm.gemini_runners("test-model")[role][0]["command"]
        redirects = "{output_file}" in command
        out = self.run_template(command)
        if redirects:  # the fake CLI's stdout went to the file instead
            out = (self.tmp / "out.json").read_text()
        return out

    def test_prompt_reaches_the_cli_as_a_single_argument(self):
        for role in ("implementor", "test_implementor", "tester", "reviewer"):
            with self.subTest(role=role):
                # --model M --approval-mode X --skip-trust -p <prompt> == 7 args.
                self.assertIn("ARGC=7", self.outputs(role))

    def test_headless_trust_and_approval_flags_are_present(self):
        """Without --skip-trust the CLI refuses to run in a directory nobody has
        interactively trusted (exit 55) — the failure mode that took the first
        real CI run down. The reviewer must use the CLI's read-only `plan` mode,
        never `yolo`."""
        runners = e2e_llm.gemini_runners("m")
        for role in ("implementor", "test_implementor", "tester", "reviewer"):
            with self.subTest(role=role):
                self.assertIn("--skip-trust", runners[role][0]["command"])
        self.assertIn("--approval-mode plan", runners["reviewer"][0]["command"])
        for role in ("implementor", "test_implementor", "tester"):
            with self.subTest(role=role):
                self.assertIn("--approval-mode yolo", runners[role][0]["command"])

    def test_prompt_carries_both_files_under_their_headers(self):
        out = self.outputs("implementor")
        self.assertIn("# System Prompt", out)
        self.assertIn("# User Prompt", out)
        self.assertIn("ROLE PROSE line one", out)
        self.assertIn("line two 'quoted'", out)
        self.assertIn("STAGE INPUT alpha beta", out)
        self.assertLess(out.index("# System Prompt"), out.index("# User Prompt"))

    def test_json_roles_redirect_stdout_to_the_output_file(self):
        for role in ("tester", "reviewer"):
            with self.subTest(role=role):
                command = e2e_llm.gemini_runners("m")[role][0]["command"]
                self.assertIn("> {output_file}", command)
                self.assertEqual("default",
                                 e2e_llm.gemini_runners("m")[role][0]["normalizer"])

    def test_file_roles_do_not_reference_the_output_file(self):
        """driver.py's output_directive() branches on this: a command with no
        {output_file} tells the role to write the status JSON itself."""
        for role in ("implementor", "test_implementor"):
            with self.subTest(role=role):
                command = e2e_llm.gemini_runners("m")[role][0]["command"]
                self.assertNotIn("{output_file}", command)


class ClaudeTemplateTestCase(unittest.TestCase):
    """The claude templates predate the per-CLI builders; they must not have
    drifted when e2e_llm.py stopped hardcoding them."""

    EXPECTED = {
        "implementor": "cat {user_file} | claude -p --model sonnet --append-system-prompt-file {system_file} --allowedTools Read Edit Write Bash",
        "test_implementor": "cat {user_file} | claude -p --model sonnet --append-system-prompt-file {system_file} --allowedTools Read Edit Write",
        "tester": "cat {user_file} | claude -p --model sonnet --append-system-prompt-file {system_file} --allowedTools Read Bash > {output_file}",
        "reviewer": "cat {user_file} | claude -p --model sonnet --append-system-prompt-file {system_file} --allowedTools Read Grep Glob > {output_file}",
    }

    def test_commands_match_the_pre_builder_strings(self):
        built = e2e_llm.claude_runners("sonnet")
        for role, command in self.EXPECTED.items():
            with self.subTest(role=role):
                self.assertEqual(command, built[role][0]["command"])

    def test_read_only_roles_get_no_write_tools(self):
        built = e2e_llm.claude_runners("sonnet")
        for role in ("tester", "reviewer"):
            with self.subTest(role=role):
                tools = built[role][0]["command"].split("--allowedTools", 1)[1]
                for forbidden in ("Write", "Edit"):
                    self.assertNotIn(forbidden, tools)


class CatalogAgreementTestCase(unittest.TestCase):
    """RUNNERS.md is what a human copy-pastes; e2e_llm.py is what CI actually
    runs. They carried the same gemini commands only by hand until a real CI run
    forced a flag change and both had to be edited separately — pin them."""

    def catalog_commands(self):
        blocks = FENCED_JSON.findall(RUNNERS_MD.read_text())
        self.assertTrue(blocks, "no ```json runner blocks found in RUNNERS.md")
        return [json.loads(b)["command"] for b in blocks]

    def test_every_harness_gemini_command_appears_in_the_catalog(self):
        catalog = self.catalog_commands()
        for role, runners in e2e_llm.gemini_runners("gemini-2.5-flash").items():
            with self.subTest(role=role):
                self.assertIn(runners[0]["command"], catalog)

    def test_catalog_gemini_commands_carry_the_headless_flags(self):
        """Anything added to the catalog later must not silently drop the flag
        that took the first real CI run down."""
        for command in self.catalog_commands():
            if command.startswith("gemini "):
                with self.subTest(command=command[:60]):
                    self.assertIn("--skip-trust", command)
                    self.assertIn("--approval-mode", command)


if __name__ == "__main__":
    unittest.main(verbosity=2)
