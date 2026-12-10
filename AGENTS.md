# Giveaway_Helper Codex rules

These rules apply only inside this Giveaway_Helper repository. Giveaway_0_2 is reference-only. Do not read or modify Legacy or other projects. Never start the Scanner, AHK, AyuGram, Telegram, Edge, UI automation, or a real forwarding action unless the user explicitly authorizes that test.

## Start of each task

1. Confirm git rev-parse --show-toplevel is this repository.
2. Inspect git status --short --branch; preserve all local changes and untracked files.
3. Run git fetch origin when GitHub is reachable. If a prior push failed, use Scripts/Sync-GitHub.ps1 -PushPending; it performs only a normal, non-force push and refuses remote divergence.
4. Work on dev by default. Never switch branches with a dirty worktree.

## Branch and commit rules

- main is the stable download branch. Do not commit or publish unverified changes there. Only update it after the user approves the working version.
- Put development and experimental work on dev.
- Stage exact reviewed paths; never use git add -A. Inspect git diff --cached --name-status, git diff --cached, and run a secret/data audit before every commit.
- After requested checks pass, create a meaningful commit on dev when the user asks to save/publish the work. If the task is incomplete and the user explicitly asks to preserve a snapshot, use a clearly labelled wip: commit on dev only after checking that it contains no secrets or runtime data.
- The local post-commit hook attempts git push -u origin HEAD for every real commit. A failed push does not undo the local commit; it records PUSH_PENDING in .git/push-status.log.
- After a commit, compare the local SHA with git ls-remote origin refs/heads/<branch>. Show PUSH_PENDING until those SHAs match.
- A fast-forward merge does not create a commit and may not trigger the hook. After user approval to promote dev, run and verify git push origin main explicitly.
- Never force-push, reset, clean, auto-merge conflicts, or discard the user's work.

## Local-only files

Keep config.ini, Input/name_of_channel.txt, Data, Output, Logs, _backups, _patch, Diagnostics, Runtime, credentials, sessions, databases, CSV exports, and AyuGram/Telegram profile files out of commits. Keep the .example templates safe and free of this PC's values.

## New developer clone

Git hooks do not transfer their local setting with a clone. On a developer clone, verify the remote and run git config --local core.hooksPath .githooks. Never configure hooks globally.
