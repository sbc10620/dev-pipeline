#!/usr/bin/env python3
"""
Repository invariants — the things the docs promise but nothing enforced.

These are not driver tests: they assert properties of the repo itself that
drift silently and are only noticed later (a version bumped without its
CHANGELOG section, a file added to the skill but not to install.sh's copy
list, a broken CLAUDE.md symlink). Standard library only; no LLM, no git,
no network.

Run:
    python3 agents/dev-pipeline-tools/test/test_repo_consistency.py
    python3 -m unittest discover -s agents/dev-pipeline-tools/test -v
"""

import os
import pathlib
import re
import unittest

# test/ -> dev-pipeline-tools/ -> agents/ -> repo root
REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
DRIVER = REPO_ROOT / "agents" / "dev-pipeline-tools" / "driver.py"
CHANGELOG = REPO_ROOT / "CHANGELOG.md"
INSTALL_SH = REPO_ROOT / "install.sh"
SOURCE_SKILL = REPO_ROOT / "agents" / "skills" / "dev-pipeline"
SOURCE_TOOLS = REPO_ROOT / "agents" / "dev-pipeline-tools"

# `## [X.Y.Z] - YYYY-MM-DD`, the Keep a Changelog heading this repo uses.
RELEASE_HEADING = re.compile(r"^## \[(\d+\.\d+\.\d+)\] - (\d{4}-\d{2}-\d{2})\s*$", re.M)

# Extensions a top-level source file must be wired into install.sh for. Scoped so
# the tools dir's test/ helpers and any stray dotfile don't register as shippable.
TOP_LEVEL_SUFFIXES = {".md", ".py", ".json"}

# `cp "${SOURCE_TOOLS}/driver.py" "${SKILLS_DST}/driver.py"` -> driver.py
CP_SOURCE = re.compile(r'^\s*cp\s+"\$\{[A-Z_]+\}/([^"]+)"', re.M)


def driver_version():
    """Read __version__ as text — never import driver.py.

    test_driver.py treats the driver as a CLI black box; do the same here so
    this file stays a pure repo-invariant check with no import side effects.
    """
    m = re.search(r'^__version__ = "([^"]+)"', DRIVER.read_text(), re.M)
    if m is None:
        raise AssertionError(f"__version__ not found in {DRIVER}")
    return m.group(1)


def install_sh_loop(anchor):
    """Extract the file list from the install.sh `for f in ...` loop whose body
    copies from `anchor` (e.g. '${SOURCE_TOOLS}/schemas/${f}').

    Anchoring on the loop BODY rather than on the list keeps this from matching
    the unrelated `.claude/agents/` stale-cleanup loop, which deliberately names
    files that no longer exist in the source tree (e.g. dp-spec-author.md).

    Quotes are stripped: the states loop quotes 'done' so shellcheck reads it as
    a list item rather than the loop keyword (SC1010).
    """
    pattern = re.compile(
        r"for f in ([^;]+); do\s*\n\s*src=\"" + re.escape(anchor) + r"\"",
        re.M,
    )
    m = pattern.search(INSTALL_SH.read_text())
    if m is None:
        raise AssertionError(
            f"no `for f in ...` loop copying from {anchor} found in {INSTALL_SH} "
            "(did the installer's structure change?)"
        )
    return [w.strip("'\"") for w in m.group(1).split()]


def copied_source_basenames():
    """Basenames of every file install.sh copies via a literal `cp "${VAR}/path"`.

    Also picks up the indirected copies (`cp "${CONFIG_EXAMPLE}" …`), whose source
    is a variable rather than a path, by resolving the assignment.
    """
    text = INSTALL_SH.read_text()
    names = {pathlib.PurePosixPath(m.group(1)).name for m in CP_SOURCE.finditer(text)}
    # cp "${CONFIG_EXAMPLE}" … / cp "${RUNNERS_CATALOG}" … -> follow the assignment
    for var in re.findall(r'^\s*cp\s+"\$\{([A-Z_]+)\}"\s', text, re.M):
        assign = re.search(r'^%s="\$\{[A-Z_]+\}/([^"]+)"' % var, text, re.M)
        if assign:
            names.add(pathlib.PurePosixPath(assign.group(1)).name)
    return names


class VersionConsistencyTestCase(unittest.TestCase):
    """AGENTS.md: 'bump __version__, add a CHANGELOG.md section' — enforced."""

    def test_version_matches_top_changelog_entry(self):
        version = driver_version()
        first = RELEASE_HEADING.search(CHANGELOG.read_text())
        self.assertIsNotNone(first, "no `## [X.Y.Z] - YYYY-MM-DD` heading in CHANGELOG.md")
        self.assertEqual(
            first.group(1), version,
            f"driver.py __version__ is {version} but the newest CHANGELOG entry is "
            f"{first.group(1)} — bump both together (see AGENTS.md 'Versioning')",
        )

    def test_changelog_versions_are_unique(self):
        versions = [m.group(1) for m in RELEASE_HEADING.finditer(CHANGELOG.read_text())]
        dupes = sorted({v for v in versions if versions.count(v) > 1})
        self.assertEqual([], dupes, f"duplicate CHANGELOG entries: {dupes}")


class SymlinkTestCase(unittest.TestCase):
    """AGENTS.md is the single source of truth; CLAUDE.md is a symlink to it."""

    @unittest.skipIf(os.name != "posix", "symlink checkout is POSIX-only")
    def test_claude_md_symlinks_to_agents_md(self):
        claude_md = REPO_ROOT / "CLAUDE.md"
        self.assertTrue(claude_md.is_symlink(), "CLAUDE.md must be a symlink, not a copy")
        self.assertEqual("AGENTS.md", os.readlink(claude_md))
        self.assertTrue(claude_md.resolve().is_file(), "CLAUDE.md symlink is dangling")


class InstallerFileListTestCase(unittest.TestCase):
    """install.sh names every copied file explicitly (so a removed file errors
    loudly instead of silently shipping). That list has to track the source
    tree — this is what catches 'added a state file, forgot the installer'."""

    def test_role_prompt_list_matches_source(self):
        listed = install_sh_loop("${SOURCE_AGENTS}/${f}")
        actual = sorted(p.name for p in (SOURCE_SKILL / "agents").glob("dp-*.md"))
        self.assertEqual(actual, sorted(listed))

    def test_state_list_matches_source(self):
        listed = install_sh_loop("${SOURCE_SKILL}/states/${f}.md")
        actual = sorted(p.stem for p in (SOURCE_SKILL / "states").glob("*.md"))
        self.assertEqual(actual, sorted(listed))

    def test_schema_list_matches_source(self):
        listed = install_sh_loop("${SOURCE_TOOLS}/schemas/${f}")
        actual = sorted(p.name for p in (SOURCE_TOOLS / "schemas").glob("*.json"))
        self.assertEqual(actual, sorted(listed))

    def test_every_top_level_source_file_is_installed(self):
        """The loops above only cover agents/, states/ and schemas/. Files copied
        by a standalone `cp` line — `SKILL.md` from the skill dir, and `driver.py`
        / `config.example.json` / `RUNNERS.md` from the tools dir — are covered by
        nothing else, so one added and never wired into the installer would simply
        be absent from every install while the whole suite stayed green.

        Matched against the installer's actual `cp` SOURCE arguments, not against
        its full text: a substring search over the whole script is satisfied by any
        incidental mention, and install.sh's usage heredoc happens to contain both
        `AGENTS.md` and `SKILL.md` — so a file with either name would have looked
        installed while not being.
        """
        copied = copied_source_basenames()
        expected = [(SOURCE_SKILL, "skill dir"), (SOURCE_TOOLS, "tools dir")]
        for src_dir, label in expected:
            with self.subTest(dir=label):
                missing = sorted(
                    p.name for p in src_dir.iterdir()
                    if p.is_file() and p.suffix in TOP_LEVEL_SUFFIXES
                    and p.name not in copied
                )
                self.assertEqual(
                    [], missing,
                    f"top-level files in the {label} that no `cp` line in install.sh "
                    "copies — wire them up, or they are missing from every install",
                )

    def test_progress_echo_counts_match(self):
        """The `(N files)` in the installer's output is hand-written; keep it honest."""
        text = INSTALL_SH.read_text()
        for label, count in (
            ("states/", len(install_sh_loop("${SOURCE_SKILL}/states/${f}.md"))),
            ("schemas/", len(install_sh_loop("${SOURCE_TOOLS}/schemas/${f}"))),
        ):
            with self.subTest(label=label):
                self.assertIn(f"{label} ({count} files)", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
