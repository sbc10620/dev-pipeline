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

import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

import e2e_llm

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
                # --model test-model --yolo -p <prompt>  ==  5 arguments.
                self.assertIn("ARGC=5", self.outputs(role))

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
