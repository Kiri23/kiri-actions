"""Automated public-repository hygiene checks.

Scans every repository file and git commit metadata for structural leaks:
local filesystem paths, personal email addresses, secret tokens, secret manager
references, or hardcoded GraphQL project IDs/owners.
"""

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

ACTION_DIR = Path(__file__).resolve().parent
REPO_ROOT = ACTION_DIR.parent


class TestPublicRepoHygiene(unittest.TestCase):
    FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
        ("macOS user path", re.compile(r"/Users/")),
        ("Linux home path", re.compile(r"/home/[a-zA-Z0-9._-]+/")),
        ("Android Termux path", re.compile(r"/data/data/com\.termux|/storage/emulated/")),
        (
            "GitHub personal token",
            re.compile(r"\b(?:ghp|gho|ghs|ghu)_[A-Za-z0-9]{10,}|\bgithub_pat_[A-Za-z0-9_]{10,}"),
        ),
        ("Service token", re.compile(r"\b(?:dp\.(?:pt|st|sa|ct)\.|xox[abp]-|AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9]{20,})")),
        ("Hardcoded project number in GraphQL", re.compile(r"projectV2\s*\(\s*number\s*:\s*\d+")),
        (
            "Hardcoded owner login in GraphQL",
            re.compile(r"(?:user|organization)\s*\(\s*login\s*:\s*\""),
        ),
    )
    EMAIL_RX = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
    ALLOWED_EMAIL_DOMAINS = ("@users.noreply.github.com", "@example.com")
    # Committer of merges and edits made from the GitHub web UI.
    ALLOWED_EXACT_EMAILS = ("noreply@github.com",)

    @classmethod
    def is_allowed_email(cls, email: str) -> bool:
        return email in cls.ALLOWED_EXACT_EMAILS or email.endswith(cls.ALLOWED_EMAIL_DOMAINS)

    def _repo_files(self) -> list[Path]:
        if (REPO_ROOT / ".git").exists():
            listed = subprocess.run(
                ["git", "-C", str(REPO_ROOT), "ls-files"],
                capture_output=True,
                text=True,
                check=False,
            )
            if listed.returncode == 0 and listed.stdout.strip():
                return sorted(
                    REPO_ROOT / rel
                    for rel in listed.stdout.splitlines()
                    if rel.strip() and (REPO_ROOT / rel).is_file()
                )
        files: list[Path] = []
        for path in REPO_ROOT.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(REPO_ROOT)
            if ".git" in rel.parts or "__pycache__" in rel.parts:
                continue
            files.append(path)
        return sorted(files)

    def test_no_forbidden_patterns_or_personal_emails_in_repo_files(self) -> None:
        violations: list[str] = []
        self_file = Path(__file__).resolve()
        for path in self._repo_files():
            if path.resolve() == self_file:
                continue
            text = path.read_text(encoding="utf-8")
            rel = path.relative_to(REPO_ROOT)
            for label, pattern in self.FORBIDDEN_PATTERNS:
                for match in pattern.finditer(text):
                    violations.append(f"{rel}: {label} ({match.group(0)!r})")
            for match in self.EMAIL_RX.finditer(text):
                email = match.group(0)
                if not self.is_allowed_email(email):
                    violations.append(f"{rel}: personal email ({email!r})")
        self.assertEqual(violations, [], "Public repo hygiene violations:\n" + "\n".join(violations))

    def test_git_commit_history_has_no_personal_emails(self) -> None:
        if not (REPO_ROOT / ".git").exists():
            return
        result = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "log", "--format=%ae%n%ce"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            return
        bad_emails = [
            email
            for email in {line.strip() for line in result.stdout.splitlines() if line.strip()}
            if not self.is_allowed_email(email)
        ]
        self.assertEqual(bad_emails, [], f"Personal emails found in git history: {bad_emails}")

    def test_git_commit_messages_have_no_forbidden_patterns(self) -> None:
        if not (REPO_ROOT / ".git").exists():
            return
        result = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "log", "--format=%H%n%B"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            return
        violations = [
            f"{label} ({match.group(0)!r})"
            for label, pattern in self.FORBIDDEN_PATTERNS
            for match in pattern.finditer(result.stdout)
        ]
        self.assertEqual(violations, [], "Forbidden patterns in commit messages:\n" + "\n".join(violations))


    def test_email_allowlist_accepts_github_ui_committer_only_exactly(self) -> None:
        self.assertTrue(self.is_allowed_email("noreply@github.com"))
        self.assertTrue(self.is_allowed_email("1+octocat@users.noreply.github.com"))
        self.assertTrue(self.is_allowed_email("octocat@example.com"))
        self.assertFalse(self.is_allowed_email("someone@gmail.com"))
        self.assertFalse(self.is_allowed_email("evil-noreply@github.com"))


if __name__ == "__main__":
    unittest.main()
