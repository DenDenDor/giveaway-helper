# Codex prompt: safely update Giveaway_Helper

Copy the entire prompt below into Codex on the second PC.

~~~text
# Safely update Giveaway_Helper from GitHub

Repository: https://github.com/DenDenDor/giveaway-helper.git
Default branch: main. Use dev only if I explicitly ask for it.

Do not access Giveaway_0_2, Legacy, or other projects. Do not start the Helper, AHK, Scanner, AyuGram, Telegram, Edge, UI automation, or send messages.

1. Confirm this folder is the Giveaway_Helper Git root and origin is exactly the private repository above.
2. Before changing anything, report:
   - git status --porcelain --untracked-files=all
   - current branch and upstream
   - local HEAD
   - whether GitHub is reachable and the selected remote branch SHA.
3. If any tracked modification, untracked-file collision with incoming files, missing upstream, diverged history, or conflict exists, STOP. Do not stash, overwrite, reset, clean, rebase, merge, or delete files. Give me the exact blocker and a safe plan.
4. Select main, unless I explicitly asked for dev. Verify the selected branch exists remotely. Run git fetch origin.
5. Recheck worktree status and ancestry. If clean and local history can fast-forward, run exactly:
   git pull --ff-only origin main
   For explicitly requested development updates, use:
   git pull --ff-only origin dev
   Never use reset --hard, clean -fd, force push, or an automatic merge.
6. Verify git rev-parse HEAD equals git rev-parse origin/<selected-branch>. If not equal, report PUSH_PENDING or the divergence and stop.
7. Confirm ignored local files (config.ini, Input/name_of_channel.txt, Data, Output, Logs, databases, CSV, backups, AyuGram/Telegram profiles) remain unchanged. Do not copy these from GitHub or another PC.
8. Check whether required dependencies changed and tell me what I need to install. Do not install or launch anything automatically.
9. If the selected branch is dev and I will make commits on this PC, verify origin, then enable only this clone's hook:
   git config --local core.hooksPath .githooks
10. Report branch and SHA before/after, status, ignored local-file preservation, and any remaining action. Never claim an update succeeded unless the SHAs match.
~~~

Everyday request: “Обнови Giveaway_Helper до последней версии с GitHub, сохрани мои настройки и данные”.
~~~
