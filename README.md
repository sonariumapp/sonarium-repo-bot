# sonarium-repo-bot

keeps the sonarium repositories identical on git.cafe, github, codeberg and
rond, and reports when they drift.

one tool, two jobs:

- `sync` — fetch each repository from its source forge and push missing branches
  and tags to its mirrors. fast-forward only; it never forces and never
  rewrites published history. divergence is reported, not fixed.
- `check` — compares every mirror ref against the source, and checks the
  policies: no agent files on codeberg, the site repo stays github-only, and
  the latest app release exists on codeberg with the same assets.

## usage

```sh
./sonarium_repo_bot.py sync --dry-run     # show what would move
./sonarium_repo_bot.py sync               # push it
./sonarium_repo_bot.py check              # drift + policy report
./sonarium_repo_bot.py run                # sync, then check
./sonarium_repo_bot.py check --only sonarium
```

exit code is `0` when everything agrees, `1` when something needs attention.

## layout

- `bot.toml` — forge urls and the repo registry: source forge, mirrors, which
  repo is named differently per forge, and which repos get history filtered.
- `sonarium_repo_bot.py` — the tool. python 3.11+, stdlib only.
- `systemd/` — user service and timer (every six hours).

## how it mirrors

each repo is fetched once into `~/.cache/sonarium-repo-bot/<source>/<name>.git`
as a bare cache, then refs are compared with `git ls-remote` and pushed by sha.
the cache is independent of the working copies in `~/Projects`, so dirty trees
and worktrees do not matter.

two repos (`sonarium-community-plugins`, `sonarium-community-themes`) get
`AGENTS.md` stripped from their history before the codeberg push. that is
deliberate: the public community repos keep contributor-policy files on github,
not on codeberg.

releases: the app's latest github release (tag, notes, assets) is mirrored to
codeberg as a download fallback. assets are checked against the github sha-256
digest and never overwritten. older releases stay on git.cafe and github.

## credentials

the tool asks the existing git credential helpers, so nothing is stored here:

- github api: `gh auth token`
- codeberg and rond api + https push: `git credential fill`
- git.cafe: ssh (`~/.ssh`)

## timer

```sh
mkdir -p ~/.config/systemd/user
cp systemd/sonarium-repo-bot.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now sonarium-repo-bot.timer
loginctl enable-linger "$USER"   # run without an active login (asks for auth)
```

`journalctl --user -u sonarium-repo-bot -n 50` shows the last run.
