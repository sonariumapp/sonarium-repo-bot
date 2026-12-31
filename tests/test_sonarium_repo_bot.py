#!/usr/bin/env python3
"""Tests for sonarium_repo_bot using local bare repositories (stdlib only)."""

import importlib.util
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "sonarium_repo_bot", ROOT / "sonarium_repo_bot.py"
)
bot = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bot)

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def git(*args, cwd=None, check=True):
    return subprocess.run(
        ["git", *map(str, args)],
        cwd=cwd,
        env=GIT_ENV,
        check=check,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def init_work_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "-b", "master", cwd=path)
    git("config", "user.email", "test@example.com", cwd=path)
    git("config", "user.name", "Test", cwd=path)
    return path


def commit_file(repo, name, content, message=None):
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    git("add", name, cwd=repo)
    git("commit", "-q", "-m", message or f"add {name}", cwd=repo)
    return git("rev-parse", "HEAD", cwd=repo).stdout.strip()


def has_filter_branch():
    p = subprocess.run(
        ["git", "filter-branch", "-h"],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return "not a git command" not in (p.stdout + p.stderr)


class BotTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.cache = self.base / "cache"
        self.source_work = init_work_repo(self.base / "source-work")
        self.source = self.base / "source.git"
        self.mirror = self.base / "mirror.git"
        commit_file(self.source_work, "README.md", "# demo\n")
        git("clone", "--bare", "-q", str(self.source_work), str(self.source))
        git("clone", "--bare", "-q", str(self.source), str(self.mirror))
        self.cfg = {
            "settings": {"cache": str(self.cache)},
            "forges": {
                "source": {
                    "kind": "git",
                    "org": "test",
                    "clone": str(self.source),
                    "web": "https://example.invalid/{org}/{repo}",
                },
                "mirror": {
                    "kind": "git",
                    "org": "test",
                    "clone": str(self.mirror),
                    "web": "https://example.invalid/{org}/{repo}",
                },
            },
            "repo": [
                {
                    "name": "demo",
                    "source": "source",
                    "mirrors": ["mirror"],
                    "strip_on": [],
                    "create_on": [],
                    "as": {},
                }
            ],
        }
        self.bot = bot.Bot(self.cfg)

    def advance_source(self, name="README.md", content="# updated\n", message="update"):
        commit_file(self.source_work, name, content, message)
        git("push", "-q", str(self.source), "master", cwd=self.source_work)
        return git("rev-parse", "HEAD", cwd=self.source_work).stdout.strip()

    def run_check(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = self.bot.cmd_check()
        return rc, out.getvalue(), err.getvalue()

    def run_sync(self, dry=False):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = self.bot.cmd_sync(dry=dry)
        return rc, out.getvalue(), err.getvalue()

    def mirror_head(self, ref="refs/heads/master"):
        return git("rev-parse", ref, cwd=self.mirror).stdout.strip()

    def test_check_reports_stale_refs_and_exits_nonzero(self):
        source_head = self.advance_source()

        rc, out, err = self.run_check()

        self.assertEqual(rc, 1)
        self.assertIn("stale refs/heads/master", out)
        self.assertIn("1 problem(s):", err)
        self.assertNotEqual(self.mirror_head(), source_head)

    def test_sync_fast_forwards_mirror_and_check_passes(self):
        source_head = self.advance_source()

        rc, out, err = self.run_sync()

        self.assertEqual(rc, 0, out + err)
        self.assertIn("pushed 1 refs", out)
        self.assertEqual(self.mirror_head(), source_head)

        rc, out, err = self.run_check()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("all good", out)

    def test_dry_run_does_not_push(self):
        self.advance_source()
        before = self.mirror_head()

        rc, out, err = self.run_sync(dry=True)

        self.assertEqual(rc, 0, out + err)
        self.assertIn("would push 1 refs: master", out)
        self.assertEqual(self.mirror_head(), before)

    def test_check_reports_extra_refs_on_mirror(self):
        git("branch", "leftover", "master", cwd=self.mirror)

        rc, out, err = self.run_check()

        self.assertEqual(rc, 1)
        self.assertIn("extra refs/heads/leftover", out)

    def test_sync_reports_diverged_and_does_not_force(self):
        mirror_work = init_work_repo(self.base / "mirror-work")
        git("fetch", "-q", str(self.mirror), "master", cwd=mirror_work)
        git("checkout", "-q", "-B", "master", "FETCH_HEAD", cwd=mirror_work)
        commit_file(mirror_work, "mirror-only.txt", "mirror\n")
        git("push", "-q", str(self.mirror), "master", cwd=mirror_work)
        before = self.mirror_head()
        self.advance_source()

        rc, out, err = self.run_sync()

        self.assertEqual(rc, 1)
        self.assertIn("refs/heads/master: diverged", err)
        self.assertEqual(self.mirror_head(), before)

    @unittest.skipUnless(has_filter_branch(), "git filter-branch is not installed")
    def test_filtered_copy_strips_agents_md_from_history(self):
        work = init_work_repo(self.base / "filtered-work")
        commit_file(work, "README.md", "# demo\n")
        commit_file(work, "AGENTS.md", "private notes\n")
        commit_file(work, "README.md", "# demo\n\nmore\n")
        bare = self.base / "filtered.git"
        git("clone", "--bare", "-q", str(work), str(bare))
        repo = {"name": "filtered", "strip_on": ["mirror"]}

        filtered = self.bot.filtered_copy(repo, bare)
        try:
            names = git(
                "log", "--all", "--name-only", "--format=", cwd=filtered
            ).stdout.splitlines()
            self.assertNotIn("AGENTS.md", names)
            self.assertIn("README.md", names)
            count = git("rev-list", "--all", "--count", cwd=filtered).stdout.strip()
            self.assertEqual(count, "2")
        finally:
            shutil.rmtree(filtered.parent, ignore_errors=True)

    def test_token_falls_back_from_missing_token_file_to_credential_helper(self):
        self.cfg["forges"]["codeberg"] = {
            "kind": "forgejo",
            "org": "sonariumapp",
            "clone": "https://codeberg.org/{org}/{repo}.git",
            "web": "https://codeberg.org/{org}/{repo}",
            "token_file": str(self.base / "missing.token"),
            "credential_host": "codeberg.org",
        }
        calls = []

        class Result:
            stdout = "username=bot\npassword=secret-token\n"

        original = bot.sh

        def fake_sh(cmd, cwd=None, check=True, stdin=None, env=None):
            calls.append(cmd)
            if cmd == ["git", "credential", "fill"]:
                return Result()
            return original(cmd, cwd=cwd, check=check, stdin=stdin, env=env)

        bot.sh = fake_sh
        try:
            self.assertEqual(self.bot.token("codeberg"), "secret-token")
        finally:
            bot.sh = original
        self.assertEqual(calls, [["git", "credential", "fill"]])

    def test_token_reads_token_file_first(self):
        token_path = self.base / "codeberg.token"
        token_path.write_text("file-token\n")
        self.cfg["forges"]["codeberg"] = {
            "kind": "forgejo",
            "org": "sonariumapp",
            "clone": "https://codeberg.org/{org}/{repo}.git",
            "web": "https://codeberg.org/{org}/{repo}",
            "token_file": str(token_path),
            "credential_host": "codeberg.org",
        }
        self.assertEqual(self.bot.token("codeberg"), "file-token")

    def test_token_error_lists_tried_sources(self):
        self.cfg["forges"]["empty"] = {
            "kind": "forgejo",
            "org": "sonariumapp",
            "clone": "https://example.invalid/{org}/{repo}.git",
            "web": "https://example.invalid/{org}/{repo}",
        }
        with self.assertRaises(bot.BotError) as ctx:
            self.bot.token("empty")
        self.assertIn("no token for empty", str(ctx.exception))

    def test_sync_release_reports_mirror_lookup_errors(self):
        self.cfg["forges"]["github"] = {"org": "sonariumapp"}
        self.cfg["forges"]["codeberg"] = {"org": "sonariumapp"}
        self.cfg["repo"][0]["releases"] = "latest"
        calls = []

        def fake_api(forge, method, path, body=None, data=None, headers=None):
            calls.append((forge, method, path))
            if forge == "github":
                return 200, {"tag_name": "v1.0.0", "name": "v1.0.0", "body": "", "assets": []}
            return 500, "upstream error"

        self.bot.api = fake_api
        with self.assertRaises(bot.BotError) as ctx:
            self.bot.sync_release(self.cfg["repo"][0])
        self.assertIn("release lookup failed: 500", str(ctx.exception))
        self.assertEqual(calls[-1][0], "codeberg")

    def test_check_release_reports_lookup_errors(self):
        self.cfg["forges"]["github"] = {"org": "sonariumapp"}
        self.cfg["forges"]["codeberg"] = {"org": "sonariumapp"}

        def fake_api(forge, method, path, body=None, data=None, headers=None):
            if forge == "github":
                return 200, {"tag_name": "v1.0.0", "assets": []}
            return 502, "bad gateway"

        self.bot.api = fake_api
        problems = []
        self.bot.check_release(self.cfg["repo"][0], problems)
        self.assertEqual(problems, ["codeberg: release lookup failed (502)"])

    def test_load_config_merges_local_overrides(self):
        main_cfg = self.base / "bot.toml"
        local_cfg = self.base / "bot.local.toml"
        main_cfg.write_text(
            "[settings]\ncache = \"cache\"\n"
            "[forges.github]\norg = \"sonariumapp\"\n"
            "[[repo]]\nname = \"sonarium\"\nsource = \"github\"\n"
        )
        local_cfg.write_text(
            "[forges.backup]\norg = \"sonariumapp\"\n"
            "[[repo]]\nname = \"sonarium\"\n"
            "mirrors = [\"gitcafe\", \"backup\"]\n"
            "strip_on = [\"backup\"]\n"
            "as = { backup = \"mirror\" }\n"
        )

        cfg = bot.load_config(main_cfg, local_cfg)

        repo = cfg["repo"][0]
        self.assertIn("backup", cfg["forges"])
        self.assertEqual(repo["mirrors"], ["gitcafe", "backup"])
        self.assertEqual(repo["strip_on"], ["backup"])
        self.assertEqual(repo["as"], {"backup": "mirror"})


if __name__ == "__main__":
    unittest.main()
