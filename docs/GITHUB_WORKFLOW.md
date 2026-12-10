# Giveaway_Helper GitHub workflow

The existing repository is public at https://github.com/DenDenDor/giveaway-helper. Anyone can clone and fetch over HTTPS without a GitHub account.

The repository has two branches:

- main: stable version for downloading on another PC.
- dev: active development; this workstation stays on dev.

Reading does not grant write access. Pushing commits requires a signed-in GitHub account that has repository write permission.

Every actual commit in this repository triggers the local .githooks/post-commit hook when it is configured. It attempts an ordinary push of the current branch and confirms the remote SHA. If network, authentication, or a non-fast-forward issue prevents delivery, the commit remains local and .git/push-status.log records PUSH_PENDING. Retry safely with:

    .\Scripts\Sync-GitHub.ps1 -PushPending

The retry script never force-pushes, merges, resets, or edits the working tree. If remote and local history diverge, it leaves PUSH_PENDING for review.

Before work, inspect git status and fetch. Stage only reviewed files. Do not track local config, recipient name, runtime data, exports, logs, backups, sessions, or profiles; .gitignore protects these. git add -A is prohibited.

Do not commit to main until the user approves the working version. After approval, a commit on main auto-pushes. A fast-forward promotion from dev creates no commit; explicitly run and verify git push origin main.

For a new developer clone, hooks are not enabled automatically. Verify the public origin, then run git config --local core.hooksPath .githooks only when development pushes are intended. This clone still needs an authorized account with write access to push. A normal second-PC installation on main needs no GitHub account and no hook setup.
