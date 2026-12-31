# sonarium-repo-bot

keeps the sonarium repositories identical on git.cafe, github and codeberg and
reports when they drift.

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

- `bot.toml` u2014 forge urls and the repo registry: source forge, mirrors, which
  repo is named differently per forge, and which repos get history filtered.
- `bot.local.toml` u2014 optional, gitignored machine-local overrides (extra
  mirrors, strip_on/create_on entries, forge urls).
- `sonarium_repo_bot.py` u2014 the tool. python 3.11+, stdlib only.
- `tests/` u2014 stdlib `unittest` suite using local bare git repositories.
- `systemd/` u2014 user service and timer (every six hours).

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

no credentials are stored in this repository. the tool tries each configured
source in order and uses the first one that yields a token:

- github api: `gh auth token`
- codeberg api: `~/.config/sonarium-repo-bot/codeberg.token` when that file
  exists, otherwise `git credential fill` for `codeberg.org`
- codeberg https push: the git credential helper
- git.cafe: ssh (`~/.ssh`)

if no source produces a token the command fails with an error listing what it
tried.

## tests

```sh
python3 -m unittest discover -s tests -v
```

## timer

```sh
mkdir -p ~/.config/systemd/user
cp systemd/sonarium-repo-bot.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now sonarium-repo-bot.timer
loginctl enable-linger "$USER"   # run without an active login (asks for auth)
```

`journalctl --user -u sonarium-repo-bot -n 50` shows the last run.
