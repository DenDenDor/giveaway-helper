# Codex prompt: safely update Giveaway_Helper

Copy the entire prompt below into Codex on the second PC.

~~~text
# Safely update Giveaway_Helper from the public GitHub repository

Repository: https://github.com/DenDenDor/giveaway-helper.git
Default branch: main. Use dev only if I explicitly ask for it.

The repository is public. Fetching and updating it over HTTPS does not require GitHub sign-in. Do not access Giveaway_0_2, Legacy, or other projects. Do not start the Helper, AHK, Scanner, AyuGram, Telegram, Edge, UI automation, or send messages.

1. Confirm this folder is the Giveaway_Helper Git root and origin is exactly the public repository above.
2. Before changing anything, report:
   - git status --porcelain --untracked-files=all
   - current branch and upstream
   - local HEAD
   - whether the selected public remote branch is reachable and its SHA.
   Do not run GitHub CLI authentication or request credentials.
3. If any tracked modification, untracked-file collision with incoming files, missing upstream, diverged history, or conflict exists, STOP. Do not stash, overwrite, reset, clean, rebase, merge, or delete files. Give me the exact blocker and a safe plan.
4. Select main, unless I explicitly asked for dev. Verify the selected branch exists remotely. Run git fetch origin over HTTPS.
5. Recheck worktree status and ancestry. If clean and local history can fast-forward, run exactly:
   git pull --ff-only origin main
   For explicitly requested development updates, use:
   git pull --ff-only origin dev
   Never use reset --hard, clean -fd, force push, or an automatic merge.
6. Verify git rev-parse HEAD equals git rev-parse origin/<selected-branch>. If not equal, report the mismatch and stop.
7. Confirm ignored local files (config.ini, Input/name_of_channel.txt, Data, Output, Logs, databases, CSV, backups, AyuGram/Telegram profiles) remain unchanged. Do not copy these from GitHub or another PC.
8. Check whether required dependencies changed and tell me what I need to install. Do not install or launch anything automatically.
9. Keep a normal stable installation on main. If I will develop on dev and explicitly request pushes, explain that pushing requires a GitHub account with write access. Only then enable this clone's hook:
   git config --local core.hooksPath .githooks
10. Report branch and SHA before/after, status, ignored local-file preservation, and any remaining action. Never claim an update succeeded unless the SHAs match.
~~~
