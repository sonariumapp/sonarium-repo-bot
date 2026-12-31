#!/usr/bin/env python3
"""sonarium repo bot.

mirrors sonarium repositories across git.cafe, github and codeberg,
and checks that every copy agrees.

commands:
  sync [--dry-run] [--only NAME]   push missing refs to the mirrors
  check [--only NAME]              report drift, missing repos and policy breaks
  run                              sync, then check (what the timer calls)
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "bot.toml"


class BotError(Exception):
    pass


def sh(cmd, cwd=None, check=True, stdin=None, env=None):
    kwargs = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    p = subprocess.run(
        cmd, cwd=cwd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=os.environ if env is None else env, **kwargs,
    )
    if check and p.returncode != 0:
        raise BotError(f"{' '.join(cmd)}: {(p.stderr or p.stdout).strip()}")
    return p


def load_config(config_path=CONFIG, local_path=None):
    config_path = Path(config_path)
    with config_path.open("rb") as f:
        cfg = tomllib.load(f)
    local = (
        Path(local_path)
        if local_path is not None
        else config_path.with_name("bot.local.toml")
    )
    if local.exists():
        with local.open("rb") as f:
            local_cfg = tomllib.load(f)
        for name, forge in local_cfg.get("forges", {}).items():
            cfg.setdefault("forges", {})[name] = forge
        for repo in cfg["repo"]:
            for override in local_cfg.get("repo", []):
                if override.get("name") == repo["name"]:
                    for m in override.get("mirrors", []):
                        if m not in repo.setdefault("mirrors", []):
                            repo["mirrors"].append(m)
                    for k in ("strip_on", "create_on"):
                        for v in override.get(k, []):
                            if v not in repo.setdefault(k, []):
                                repo[k].append(v)
                    repo.setdefault("as", {}).update(override.get("as", {}))
    for repo in cfg["repo"]:
        repo.setdefault("mirrors", [])
        repo.setdefault("as", {})
        repo.setdefault("strip_on", [])
        repo.setdefault("create_on", [])
    return cfg


class Bot:
    def __init__(self, cfg):
        self.cfg = cfg
        self.cache = Path(os.path.expanduser(cfg["settings"]["cache"]))
        self.cache.mkdir(parents=True, exist_ok=True)
        self.errors = []
        self.tokens = {}
        self.dry = False

    # ---- forge helpers -------------------------------------------------

    def forge(self, name):
        return self.cfg["forges"][name]

    def repo_name(self, repo, forge):
        return repo["as"].get(forge, repo["name"])

    def clone_url(self, repo, forge):
        f = self.forge(forge)
        return f["clone"].format(org=f["org"], repo=self.repo_name(repo, forge))

    def web_url(self, repo, forge):
        f = self.forge(forge)
        return f["web"].format(org=f["org"], repo=self.repo_name(repo, forge))

    def token(self, forge):
        if forge in self.tokens:
            return self.tokens[forge]
        f = self.forge(forge)
        tok = ""
        tried = []
        token_file = f.get("token_file")
        if token_file:
            path = Path(os.path.expanduser(token_file))
            tried.append(str(path))
            if path.is_file():
                tok = path.read_text().strip()
        if not tok and f.get("token_command"):
            tried.append(" ".join(f["token_command"]))
            try:
                tok = sh(f["token_command"]).stdout.strip()
            except BotError:
                tok = ""
        if not tok and f.get("credential_host"):
            host = f["credential_host"]
            tried.append(f"git credential ({host})")
            try:
                out = sh(
                    ["git", "credential", "fill"],
                    stdin=f"protocol=https\nhost={host}\n\n",
                    env=dict(os.environ, GIT_TERMINAL_PROMPT="0"),
                ).stdout
            except BotError:
                out = ""
            for line in out.splitlines():
                if line.startswith("password="):
                    tok = line.split("=", 1)[1]
                    break
        if not tok:
            sources = ", ".join(tried) or "no token source configured"
            raise BotError(f"no token for {forge} (tried: {sources})")
        self.tokens[forge] = tok
        return tok

    def api(self, forge, method, path, body=None, data=None, headers=None):
        f = self.forge(forge)
        if not f.get("api"):
            raise BotError(f"{forge} has no api")
        hdrs = {"Authorization": f"token {self.token(forge)}"}
        if body is not None:
            data = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        hdrs.update(headers or {})
        req = urllib.request.Request(f["api"] + path, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                payload = json.loads(raw)
            except Exception:
                payload = raw.decode(errors="replace")
            return e.code, payload
        except urllib.error.URLError as e:
            raise BotError(f"{forge} api request failed: {e.reason}")

    # ---- git helpers ---------------------------------------------------

    def cache_path(self, repo):
        return self.cache / repo["source"] / f"{repo['name']}.git"

    def fetch_source(self, repo):
        path = self.cache_path(repo)
        url = self.clone_url(repo, repo["source"])
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            sh(["git", "clone", "--bare", "--quiet", url, str(path)])
            sh(["git", "-C", str(path), "config", "remote.origin.fetch", "+refs/heads/*:refs/heads/*"])
            sh(["git", "-C", str(path), "config", "--add", "remote.origin.fetch", "+refs/tags/*:refs/tags/*"])
        else:
            sh(["git", "-C", str(path), "remote", "set-url", "origin", url])
        sh(["git", "-C", str(path), "fetch", "--quiet", "--prune", "origin"])
        return path

    @staticmethod
    def refs(path):
        out = sh(
            ["git", "-C", str(path), "for-each-ref",
             "--format=%(objectname) %(refname)", "refs/heads", "refs/tags"],
        ).stdout
        refs = {}
        for line in out.splitlines():
            if not line.strip():
                continue
            sha, ref = line.split(" ", 1)
            refs[ref] = sha
        return refs

    @staticmethod
    def default_branch(path):
        p = sh(["git", "-C", str(path), "symbolic-ref", "--short", "HEAD"], check=False)
        return p.stdout.strip() or "main"

    @staticmethod
    def is_missing_repo_error(message):
        lowered = message.lower()
        return (
            "not found" in lowered
            or "404" in message
            or "does not appear" in lowered
        )

    def remote_refs(self, repo, forge, create=False):
        url = self.clone_url(repo, forge)
        p = sh(["git", "ls-remote", "--heads", "--tags", url], check=False)
        if p.returncode != 0:
            err = (p.stderr or p.stdout).strip()
            if create and self.is_missing_repo_error(err):
                if self.forge(forge).get("create_by_push"):
                    return {}
                self.create_repo(repo, forge)
                p = sh(["git", "ls-remote", "--heads", "--tags", url], check=False)
                err = (p.stderr or p.stdout).strip()
            if p.returncode != 0:
                detail = err.splitlines()[-1] if err else "ls-remote failed"
                raise BotError(f"{forge} {self.repo_name(repo, forge)}: {detail}")
        refs = {}
        for line in p.stdout.splitlines():
            if not line.strip():
                continue
            sha, ref = line.split("\t", 1)
            if ref.endswith("^{}"):
                continue
            refs[ref] = sha
        return refs

    def create_repo(self, repo, forge):
        f = self.forge(forge)
        name = self.repo_name(repo, forge)
        private = repo.get("private", False)
        status, data = self.api(forge, "POST", f"/orgs/{f['org']}/repos",
                                {"name": name, "private": private, "auto_init": False})
        if status not in (201, 409):
            raise BotError(f"cannot create {forge}/{name}: {status} {data}")

    def is_ancestor(self, path, a, b):
        if sh(["git", "-C", str(path), "cat-file", "-e", a], check=False).returncode != 0:
            return False
        return sh(["git", "-C", str(path), "merge-base", "--is-ancestor", a, b],
                  check=False).returncode == 0

    def classify_ref(self, path, src_sha, mirror_sha):
        if mirror_sha is None:
            return "missing"
        if mirror_sha == src_sha:
            return "in-sync"
        if self.is_ancestor(path, mirror_sha, src_sha):
            return "stale"
        if self.is_ancestor(path, src_sha, mirror_sha):
            return "ahead"
        return "diverged"

    def check_refs(self, path, src_refs, mirror_refs):
        problems = []
        for ref, sha in sorted(src_refs.items()):
            state = self.classify_ref(path, sha, mirror_refs.get(ref))
            if state != "in-sync":
                problems.append(f"{state} {ref}")
        for ref in sorted(set(mirror_refs) - set(src_refs)):
            problems.append(f"extra {ref}")
        return problems

    # ---- filtered history for codeberg ---------------------------------

    def filtered_copy(self, repo, src):
        tmp = Path(tempfile.mkdtemp(prefix=f"sonarium-bot-{repo['name']}-")) / "repo.git"
        try:
            sh(["git", "clone", "--quiet", "--bare", str(src), str(tmp)])
            env = dict(os.environ, FILTER_BRANCH_SQUELCH_WARNING="1")
            p = subprocess.run(
                ["git", "-C", str(tmp), "filter-branch", "-f", "--index-filter",
                 "git rm --cached --ignore-unmatch AGENTS.md", "--prune-empty",
                 "--tag-name-filter", "cat", "--", "--all"],
                text=True, capture_output=True, env=env,
            )
            if p.returncode != 0:
                raise BotError(f"{repo['name']}: filter-branch failed: {p.stderr.strip()}")
            out = sh(["git", "-C", str(tmp), "for-each-ref", "--format=%(refname)", "refs/original"]).stdout
            for ref in out.splitlines():
                sh(["git", "-C", str(tmp), "update-ref", "-d", ref])
            return tmp
        except Exception:
            shutil.rmtree(tmp.parent, ignore_errors=True)
            raise

    # ---- sync ----------------------------------------------------------

    def plan_refs(self, src, src_refs, mirror_refs):
        push, notes = [], []
        for ref, sha in sorted(src_refs.items()):
            state = self.classify_ref(src, sha, mirror_refs.get(ref))
            if state == "missing" or state == "stale":
                push.append((sha, ref))
            elif state == "ahead":
                notes.append(f"{ref}: mirror is ahead")
            elif state == "diverged":
                notes.append(f"{ref}: diverged")
        extra = sorted(set(mirror_refs) - set(src_refs))
        if extra:
            notes.append(f"extra on mirror: {', '.join(extra[:5])}" + (" ..." if len(extra) > 5 else ""))
        return push, notes

    def sync_repo(self, repo):
        src = self.fetch_source(repo)
        src_refs = self.refs(src)
        out = []
        for forge in repo["mirrors"]:
            url = self.clone_url(repo, forge)
            try:
                mirror_refs = self.remote_refs(repo, forge, create=forge in repo["create_on"])
            except BotError as e:
                self.errors.append(str(e))
                out.append(f"  {forge:<9} missing: {e}")
                continue

            push_src = src
            tmp = None
            if forge in repo["strip_on"]:
                tmp = self.filtered_copy(repo, src)
                push_src = tmp
                refs = self.refs(tmp)
            else:
                refs = src_refs

            try:
                push, notes = self.plan_refs(push_src, refs, mirror_refs)
                for note in notes:
                    self.errors.append(f"{repo['name']} -> {forge}: {note}")
                if not push:
                    out.append(f"  {forge:<9} ok ({len(refs)} refs)")
                    continue
                if self.dry:
                    out.append(f"  {forge:<9} would push {len(push)} refs: "
                               + ", ".join(r.split('/')[-1] for _, r in push[:6])
                               + (" ..." if len(push) > 6 else ""))
                    continue
                args = [f"{sha}:{ref}" for sha, ref in push]
                p = sh(["git", "-C", str(push_src), "push", "--quiet", url] + args, check=False)
                if p.returncode != 0:
                    self.errors.append(f"{repo['name']} -> {forge}: push failed: {p.stderr.strip()}")
                    out.append(f"  {forge:<9} push failed")
                else:
                    out.append(f"  {forge:<9} pushed {len(push)} refs")
            finally:
                if tmp is not None:
                    shutil.rmtree(tmp.parent, ignore_errors=True)

        if repo.get("releases") == "latest":
            try:
                msg = self.sync_release(repo)
                if msg:
                    out.append(f"  releases  {msg}")
            except BotError as e:
                self.errors.append(f"{repo['name']} releases: {e}")
                out.append(f"  releases  failed: {e}")
        return out

    # ---- releases ------------------------------------------------------

    def sync_release(self, repo, target="codeberg"):
        """mirror the latest github release (tag + assets) to the target forge."""
        status, rel = self.api("github", "GET", f"/repos/{self.forge('github')['org']}/{self.repo_name(repo, 'github')}/releases/latest")
        if status != 200:
            return f"no github release ({status})"
        tag = rel["tag_name"]
        org = self.forge(target)["org"]
        name = self.repo_name(repo, target)
        tag_path = quote(tag, safe="")
        status, tgt = self.api(target, "GET", f"/repos/{org}/{name}/releases/tags/{tag_path}")
        if status == 404:
            if self.dry:
                return f"would create {tag} with {len(rel['assets'])} assets"
            status, tgt = self.api(target, "POST", f"/repos/{org}/{name}/releases", {
                "tag_name": tag, "name": rel.get("name") or tag, "body": rel.get("body") or "",
                "draft": False, "prerelease": rel.get("prerelease", False),
            })
            if status not in (200, 201):
                raise BotError(f"create failed: {status} {tgt}")
        elif status != 200:
            raise BotError(f"release lookup failed: {status} {tgt}")
        existing = {a["name"]: a["size"] for a in (tgt.get("assets") or [])}
        uploaded = 0
        for asset in rel["assets"]:
            aname = asset["name"]
            if aname in existing:
                if existing[aname] != asset["size"]:
                    self.errors.append(f"{repo['name']} release {tag}: {aname} size differs on {target}")
                continue
            if self.dry:
                uploaded += 1
                continue
            try:
                with urllib.request.urlopen(asset["browser_download_url"], timeout=600) as r:
                    blob = r.read()
            except urllib.error.URLError as e:
                raise BotError(f"download {aname}: {e.reason}")
            digest = (asset.get("digest") or "").removeprefix("sha256:")
            if digest:
                got = hashlib.sha256(blob).hexdigest()
                if got != digest:
                    raise BotError(f"{aname}: sha256 mismatch")
            status, data = self.api(
                target, "POST",
                f"/repos/{org}/{name}/releases/{tgt['id']}/assets?name={quote(aname, safe='')}",
                data=blob, headers={"Content-Type": "application/octet-stream"},
            )
            if status not in (200, 201):
                raise BotError(f"upload {aname}: {status} {data}")
            uploaded += 1
        if uploaded:
            return f"{tag}: uploaded {uploaded} assets"
        return f"{tag}: ok"

    # ---- checks --------------------------------------------------------

    def check_repo(self, repo):
        problems = []
        try:
            src = self.fetch_source(repo)
        except BotError as e:
            return [f"source: {e}"]
        src_refs = self.refs(src)
        default = self.default_branch(src)
        filtered = None
        filtered_refs = None
        try:
            if repo["strip_on"]:
                filtered = self.filtered_copy(repo, src)
                filtered_refs = self.refs(filtered)
            for forge in repo["mirrors"]:
                try:
                    mrefs = self.remote_refs(repo, forge)
                except BotError as e:
                    problems.append(f"{forge}: {e}")
                    continue
                if forge in repo["strip_on"]:
                    cmp_src, refs = filtered, filtered_refs
                else:
                    cmp_src, refs = src, src_refs
                for problem in self.check_refs(cmp_src, refs, mrefs):
                    problems.append(f"{forge}: {problem}")
        finally:
            if filtered is not None:
                shutil.rmtree(filtered.parent, ignore_errors=True)

        if repo.get("readme", True) and default:
            tree = sh(["git", "-C", str(src), "ls-tree", "-r", "--name-only", default]).stdout.splitlines()
            if not any(p.lower() == "readme.md" for p in tree):
                problems.append("no README.md on default branch")

        if "codeberg" in repo["mirrors"]:
            org = self.forge("codeberg")["org"]
            name = self.repo_name(repo, "codeberg")
            status, data = self.api("codeberg", "GET",
                                    f"/repos/{org}/{name}/git/trees/{default}?recursive=1&per_page=1000")
            if status == 200:
                bad = [e["path"] for e in data.get("tree", [])
                       if e.get("type") == "blob" and e["path"].split("/")[-1].lower() in ("agents.md", "claude.md")]
                if bad:
                    problems.append(f"codeberg: agent file present ({', '.join(bad[:3])})")
            elif status != 404:
                problems.append(f"codeberg: tree check failed ({status})")

        if repo.get("releases") == "latest":
            try:
                self.check_release(repo, problems)
            except BotError as e:
                problems.append(f"releases: {e}")
        return problems

    def check_release(self, repo, problems):
        status, rel = self.api("github", "GET",
                               f"/repos/{self.forge('github')['org']}/{self.repo_name(repo, 'github')}/releases/latest")
        if status != 200:
            return
        tag = rel["tag_name"]
        org = self.forge("codeberg")["org"]
        name = self.repo_name(repo, "codeberg")
        status, tgt = self.api("codeberg", "GET", f"/repos/{org}/{name}/releases/tags/{quote(tag, safe='')}")
        if status == 404:
            problems.append(f"codeberg: release {tag} missing")
            return
        if status != 200:
            problems.append(f"codeberg: release lookup failed ({status})")
            return
        have = {a["name"]: a["size"] for a in (tgt.get("assets") or [])}
        for asset in rel["assets"]:
            if asset["name"] not in have:
                problems.append(f"codeberg: release asset {asset['name']} missing")
            elif have[asset["name"]] != asset["size"]:
                problems.append(f"codeberg: release asset {asset['name']} size differs")

    def check_site_github_only(self):
        problems = []
        for repo in self.cfg["repo"]:
            if repo["name"] != "sonarium-site":
                continue
            for forge in ("codeberg", "backup"):
                if forge not in self.cfg.get("forges", {}):
                    continue
                try:
                    self.remote_refs(repo, forge)
                    problems.append(f"{forge}: site repo still exists")
                except BotError as e:
                    if not self.is_missing_repo_error(str(e)):
                        problems.append(f"{forge}: cannot check site repo ({e})")
        return problems

    # ---- commands ------------------------------------------------------

    def cmd_sync(self, only=None, dry=False):
        self.dry = dry
        for repo in self.cfg["repo"]:
            if only and repo["name"] != only:
                continue
            print(f"{repo['name']}:")
            for line in self.sync_repo(repo):
                print(line)
        return self.report()

    def cmd_check(self, only=None):
        for repo in self.cfg["repo"]:
            if only and repo["name"] != only:
                continue
            problems = self.check_repo(repo)
            mark = "ok" if not problems else f"{len(problems)} issue(s)"
            print(f"{repo['name']:<34} {mark}")
            for p in problems:
                print(f"  - {p}")
                self.errors.append(f"{repo['name']}: {p}")
        site_problems = self.check_site_github_only()
        if site_problems:
            print(f"{'sonarium-site':<34} {len(site_problems)} issue(s)")
            for p in site_problems:
                print(f"  - {p}")
                self.errors.append(f"sonarium-site: {p}")
        return self.report(show_details=False)

    def report(self, show_details=True):
        if self.errors:
            print(f"\n{len(self.errors)} problem(s):", file=sys.stderr)
            if show_details:
                for e in self.errors:
                    print(f"  - {e}", file=sys.stderr)
            return 1
        print("\nall good")
        return 0


def main():
    cfg = load_config()
    bot = Bot(cfg)
    ap = argparse.ArgumentParser(description="sonarium repo bot")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--only")
    c = sub.add_parser("check")
    c.add_argument("--only")
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.cmd == "sync":
        return bot.cmd_sync(args.only, args.dry_run)
    if args.cmd == "check":
        return bot.cmd_check(args.only)
    if args.cmd == "run":
        rc = bot.cmd_sync(dry=args.dry_run)
        if rc:
            return rc
        return bot.cmd_check()
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BotError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
