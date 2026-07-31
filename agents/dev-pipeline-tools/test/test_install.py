#!/usr/bin/env python3
"""
Smoke tests for install.sh — the installer had no test coverage at all.

Installs into throwaway directories and asserts what the installer promises:
the canonical .agents/ tree is complete, the .claude/ mirror is a real copy of
it, the Cline pointer exists, the installed driver self-reports the source
version, no config is created, and a second run converges to the same tree
(the .gitignore append is the classic non-idempotent spot).

Standard library only; no LLM, no network. Needs `bash` and `python3`.

Run:
    python3 agents/dev-pipeline-tools/test/test_install.py
    python3 -m unittest discover -s agents/dev-pipeline-tools/test -v
"""

import hashlib
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

from test_repo_consistency import REPO_ROOT, SOURCE_SKILL, SOURCE_TOOLS, driver_version

INSTALL_SH = REPO_ROOT / "install.sh"
SKILL_REL = ".agents/skills/dev-pipeline"
CLAUDE_REL = ".claude/skills/dev-pipeline"
CLINE_REL = ".clinerules/workflows/dev-pipeline.md"

requires_bash = unittest.skipUnless(shutil.which("bash"), "bash not on PATH")


def install(dest):
    """Run the installer against `dest`; return the CompletedProcess."""
    return subprocess.run(
        ["bash", str(INSTALL_SH), str(dest)],
        capture_output=True, text=True,
    )


def expected_skill_tree():
    """The exact tree install.sh must produce: installed relative path -> the
    sha256 of the SOURCE file it must be a copy of.

    Derived from the source tree rather than hardcoded, so adding a state or
    schema updates the expectation automatically (test_repo_consistency.py
    separately proves install.sh's own copy lists match that same tree).

    Mapping to source *content*, not just to names, is the point: an installer
    that creates every expected filename with the wrong bytes — the whole tree
    copied from one source file, or truncated to empty — is indistinguishable
    from a correct one if you only check existence.
    """
    tree = {
        "SKILL.md": SOURCE_SKILL / "SKILL.md",
        "driver.py": SOURCE_TOOLS / "driver.py",
        "config.example.json": SOURCE_TOOLS / "config.example.json",
        "RUNNERS.md": SOURCE_TOOLS / "RUNNERS.md",
    }
    for p in (SOURCE_SKILL / "agents").glob("dp-*.md"):
        tree[f"agents/{p.name}"] = p
    for p in (SOURCE_SKILL / "states").glob("*.md"):
        tree[f"states/{p.name}"] = p
    for p in (SOURCE_TOOLS / "schemas").glob("*.json"):
        tree[f"schemas/{p.name}"] = p
    return {rel: digest(src) for rel, src in tree.items()}


def digest(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def tree_digest(root):
    """Map every file under `root` to its sha256, keyed by relative path."""
    out = {}
    for p in sorted(pathlib.Path(root).rglob("*")):
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            out[rel] = digest(p)
    return out


@requires_bash
class InstallTestCase(unittest.TestCase):
    """One install into a pristine directory."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="dp-install-")
        # addClassCleanup, not tearDownClass: tearDownClass does not run if
        # setUpClass raises, which would leak the directory on any install error.
        cls.addClassCleanup(tmp.cleanup)
        cls.dest = pathlib.Path(tmp.name)
        cls.proc = install(cls.dest)

    def test_exits_clean(self):
        self.assertEqual(0, self.proc.returncode, self.proc.stderr)

    def test_canonical_skill_tree_is_complete(self):
        skill = self.dest / SKILL_REL
        missing = sorted(f for f in expected_skill_tree() if not (skill / f).is_file())
        self.assertEqual([], missing)

    def test_installed_files_are_copies_of_their_source(self):
        """Every installed file must hash-match the source file it came from.

        Existence alone is not enough: `cp` the wrong source, or an empty file,
        under the right name and a names-only check still passes.
        """
        skill = self.dest / SKILL_REL
        wrong = sorted(
            rel for rel, want in expected_skill_tree().items()
            if not (skill / rel).is_file() or digest(skill / rel) != want
        )
        self.assertEqual([], wrong)

    def test_installed_files_are_real_files_not_symlinks(self):
        """A symlink back into the source repo passes every content check —
        `read_bytes()` and `is_file()` both follow it — while defeating the whole
        point of installing: the copy must keep working with the source repo
        absent (AGENTS.md, "Installation"). Hash equality is necessary but not
        sufficient; this is the other half.
        """
        for root in (self.dest / SKILL_REL, self.dest / CLAUDE_REL):
            links = sorted(
                p.relative_to(root).as_posix()
                for p in root.rglob("*") if p.is_symlink()
            )
            with self.subTest(tree=root.name):
                self.assertEqual([], links)

    def test_install_survives_the_source_repo_being_unreachable(self):
        """The end-to-end version of the check above: an install that only works
        while the source tree is readable is not an install."""
        staging = self.dest.parent / "dp-src-copy"
        if staging.exists():
            shutil.rmtree(staging)
        shutil.copytree(REPO_ROOT, staging, symlinks=True,
                        ignore=shutil.ignore_patterns(".git", "__pycache__"))
        self.addCleanup(shutil.rmtree, staging, True)

        target = self.dest.parent / "dp-detached-target"
        target.mkdir(exist_ok=True)
        self.addCleanup(shutil.rmtree, target, True)
        self.assertEqual(0, subprocess.run(
            ["bash", str(staging / "install.sh"), str(target)],
            capture_output=True, text=True).returncode)

        shutil.rmtree(staging)  # the source is now gone
        proc = subprocess.run(
            [sys.executable, str(target / SKILL_REL / "driver.py"), "--version"],
            capture_output=True, text=True)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual(f"dev-pipeline {driver_version()}", proc.stdout.strip())

    def test_no_unexpected_files_installed(self):
        """The installed tree is exactly the expected set — nothing extra."""
        self.assertEqual(
            sorted(expected_skill_tree()), sorted(tree_digest(self.dest / SKILL_REL)))

    def test_claude_mirror_is_a_real_copy(self):
        claude = self.dest / CLAUDE_REL
        self.assertTrue(claude.is_dir())
        self.assertFalse(
            claude.is_symlink(),
            "Claude Code skill discovery does not follow a symlinked skill dir (#14836)",
        )
        self.assertEqual(tree_digest(self.dest / SKILL_REL), tree_digest(claude))

    def test_cline_pointer_written(self):
        pointer = self.dest / CLINE_REL
        self.assertTrue(pointer.is_file())
        self.assertIn(f"{SKILL_REL}/SKILL.md", pointer.read_text())

    def test_installed_driver_reports_source_version(self):
        proc = subprocess.run(
            [sys.executable, str(self.dest / SKILL_REL / "driver.py"), "--version"],
            capture_output=True, text=True,
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertEqual(f"dev-pipeline {driver_version()}", proc.stdout.strip())

    def test_does_not_create_the_config(self):
        """The skill bootstraps it on first run (driver bootstrap-config)."""
        self.assertFalse((self.dest / ".dev-pipeline" / "dev-pipeline.config.json").exists())

    def test_creates_gitignore_with_runtime_dir(self):
        lines = (self.dest / ".gitignore").read_text().splitlines()
        self.assertIn(".dev-pipeline/", lines)


@requires_bash
class IdempotencyTestCase(unittest.TestCase):
    """Re-running the installer (the upgrade path) must converge."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="dp-install-idem-")
        self.dest = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def gitignore_entries(self):
        lines = (self.dest / ".gitignore").read_text().splitlines()
        return [ln for ln in lines if ln == ".dev-pipeline/"]

    def test_second_run_produces_an_identical_tree(self):
        self.assertEqual(0, install(self.dest).returncode)
        first = {rel: tree_digest(self.dest / rel) for rel in (SKILL_REL, CLAUDE_REL)}
        self.assertEqual(0, install(self.dest).returncode)
        second = {rel: tree_digest(self.dest / rel) for rel in (SKILL_REL, CLAUDE_REL)}
        self.assertEqual(first, second)

    def test_gitignore_entry_is_not_duplicated(self):
        install(self.dest)
        install(self.dest)
        self.assertEqual(1, len(self.gitignore_entries()))

    def test_appends_once_to_a_preexisting_gitignore(self):
        (self.dest / ".gitignore").write_text("node_modules/\n")
        install(self.dest)
        install(self.dest)
        self.assertEqual(1, len(self.gitignore_entries()))
        self.assertIn("node_modules/", (self.dest / ".gitignore").read_text())

    def test_removes_files_dropped_from_a_newer_release(self):
        """install.sh rm -rf's the skill tree first, so a stale file from an
        older install must not survive into the .claude/ mirror either."""
        install(self.dest)
        for rel in (SKILL_REL, CLAUDE_REL):
            (self.dest / rel / "states" / "obsolete.md").write_text("stale\n")
        install(self.dest)
        for rel in (SKILL_REL, CLAUDE_REL):
            with self.subTest(tree=rel):
                self.assertFalse((self.dest / rel / "states" / "obsolete.md").exists())


@requires_bash
class UsageTestCase(unittest.TestCase):
    def test_help_exits_zero(self):
        for arg in ([], ["--help"], ["-h"]):
            with self.subTest(arg=arg):
                proc = subprocess.run(
                    ["bash", str(INSTALL_SH), *arg], capture_output=True, text=True)
                self.assertEqual(0, proc.returncode)
                self.assertIn("Usage: bash install.sh", proc.stdout)

    def test_missing_project_dir_fails(self):
        proc = subprocess.run(
            ["bash", str(INSTALL_SH), "/nonexistent/dev-pipeline-target"],
            capture_output=True, text=True)
        self.assertNotEqual(0, proc.returncode)


if __name__ == "__main__":
    unittest.main(verbosity=2)
