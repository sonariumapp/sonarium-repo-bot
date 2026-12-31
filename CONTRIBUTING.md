# contributing

small, reviewable changes only - one logical change per pull request. read README.md first; it covers the layout, policy checks and credential handling. never commit credentials or local config.

## commits

sign off every commit (`git commit -s`): `Signed-off-by: Your Name <you@example.com>`. keep subjects short, lowercase and imperative.

## before opening anything

- verify your change with `./sonarium_repo_bot.py check` and `sync --dry-run` where relevant, and paste the output in the pull request
- keep changes focused and in the style of the repository

## know your code

know what every line does. if you can't explain it, don't send it.

reviewers here are people, not bots: expect to answer questions about your code, and don't open one you can't back up. unattended drive-by or bot PRs get closed.

## ai-assisted contributions

no autonomous AI-agent contributions from new contributors. no vibecoded PRs. every change must be understood, tested and owned by the contributor personally; if you can't explain your code, don't send it.

AI-assisted contributions are welcome when you personally review, understand and test the result. disclose the assistance in every commit with an `Assisted-by: <tool or model>` trailer alongside your `Signed-off-by` trailer. do not send unreviewed generated code, and do not open a PR you cannot explain.
