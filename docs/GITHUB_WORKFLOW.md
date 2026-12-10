# Giveaway_Helper GitHub workflow

The private giveaway-helper repository has two branches:

- main: approved, stable version for downloading on another PC.
- dev: active development and experiments; this workstation stays on dev.

Every actual commit in this repository triggers the local .githooks/post-commit hook. It attempts an ordinary push of the current branch and confirms the remote SHA. If network, authentication, or a non-fast-forward issue prevents delivery, the commit remains local and .git/push-status.log records PUSH_PENDING. Retry safely with:

    .\Scripts\Sync-GitHub.ps1 -PushPending

The retry script never force-pushes, merges, resets, or edits the working tree. If remote and local history diverge, it leaves PUSH_PENDING for review.

Before work, inspect git status and fetch. Stage only reviewed files. Do not track local config, recipient name, runtime data, exports, logs, backups, sessions, or profiles; .gitignore protects these. git add -A is prohibited.

Do not commit to main until the user approves the working version. After approval, a commit on main auto-pushes. A fast-forward promotion from dev creates no commit; explicitly run and verify git push origin main.

For a new developer clone, hooks are not enabled automatically. Verify the private origin, then run git config --local core.hooksPath .githooks.
