# Codex prompt: install Giveaway_Helper on a second PC

Copy the entire prompt below into Codex on the second PC.

~~~text
# Install Giveaway_Helper from the private GitHub repository

Repository: https://github.com/DenDenDor/giveaway-helper.git
Stable branch: main

Work only in the folder I choose for Giveaway_Helper. Do not access Giveaway_0_2, Legacy, or other projects. Do not start AHK, the Scanner, AyuGram, Telegram, Edge, UI automation, or send messages.

1. Check that Git is installed. Check whether I am signed into GitHub with my own account and can read the private repository. Do not ask me to paste a token, password, cookie, or another person's credentials. If access is denied, stop and tell me to give the repository owner my GitHub username so they can invite me; I must accept the invitation using my own account.
2. Show the proposed destination folder and check it does not contain another project or local work. If it exists and is non-empty, stop without cloning over it.
3. Verify that the repository URL is the private DenDenDor/giveaway-helper repository and that main exists. Clone only the main branch into the destination I selected:
   git clone --branch main --single-branch https://github.com/DenDenDor/giveaway-helper.git <chosen-folder>
   Do not clone or copy Data, Output, Logs, config.ini, the actual Input/name_of_channel.txt, backups, Telegram/AyuGram profiles, or files from another PC.
4. Confirm the clone is on main, and local HEAD equals origin/main.
5. Only when absent, create local settings from templates:
   - copy config.example.ini to config.ini;
   - copy Input/name_of_channel.example.txt to Input/name_of_channel.txt.
   Never overwrite an existing local config or recipient file. Do not copy real values from the owner's computer. Ask me to enter my own ChatId, StartIndex, AyuGram path if needed, and exact recipient name.
6. Explain prerequisites and installation commands, but do not launch anything automatically: Windows, Python via py -3, AutoHotkey v2, AyuGram installed and signed in, Tesseract OCR if the OCR fallback needs it, and:
   py -3 -m pip install -r requirements.txt
   py -3 -m pip install -r Scripts/python/requirements_ocr.txt
   Do not run these commands unless I ask you to install dependencies.
7. Do not configure developer push hooks on this stable main-only installation. If I explicitly want to develop on dev, first check git status, then checkout dev and enable the local hook only for this clone with:
   git config --local core.hooksPath .githooks
   Explain that this permits commits in this clone to push to the private repository.
8. Report the clone path, branch and SHA; list any setup values I still need to enter. Do not run the application.
~~~
