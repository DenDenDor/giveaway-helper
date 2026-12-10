# Giveaway Helper v1.5 (Windows)

Giveaway_Helper is a portable Windows project based on the Giveaway_0_2 Scanner, with an additional forwarding step. This repository contains the project source; it does not contain personal settings or runtime data.

## Public repository

Anyone can download the public repository over HTTPS without a GitHub account:

```powershell
git clone --branch main --single-branch https://github.com/DenDenDor/giveaway-helper.git Giveaway_Helper
```

Use a new, empty destination folder. For Codex instructions for a second PC, see [install](docs/CODEX_INSTALL_SECOND_PC.md) and [update](docs/CODEX_UPDATE_SECOND_PC.md).

## Requirements and setup

Install Windows, Git, Python 3 with the `py -3` launcher, AutoHotkey v2, and AyuGram. Install the Python packages from the project folder:

```powershell
py -3 -m pip install -r requirements.txt
py -3 -m pip install -r Scripts/python/requirements_ocr.txt
```

Tesseract OCR and English/Russian language data may be needed for OCR fallbacks.

Create local settings from the templates only if the files do not already exist:

- Copy `config.example.ini` to `config.ini`.
- Copy `Input/name_of_channel.example.txt` to `Input/name_of_channel.txt`.

Enter your own ChatId and scan settings in `config.ini`, and the exact recipient name in `Input/name_of_channel.txt`. Never replace existing local settings with another computer's files. The templates contain no personal values.

Set `MaxIndicesPerRun=0` to scan without a per-run index limit; the scanner continues until it reaches the end of the source or you press `Esc`. A positive value can be used when an intentionally limited run is desired.

When you choose to run the application, double-click `Run_Helper.ahk`. It may open AyuGram and resumes from local state in `Data/scan_state.json`. Results and logs are stored locally under `Output`, `Data`, and `Logs`.

## Portability and data

The project uses paths relative to its folder and can be placed in any suitable Windows directory. It does not depend on a particular user profile or OneDrive location. Personal configuration, recipient name, databases, exports, logs, backups, and messaging-app profiles are excluded from Git.

The scanner can forward newly scanned unique source posts. Telegram restrictions may prevent forwarding in some channels or posts. GUI and OCR recognition can depend on application version, language, and display scaling.

## Forwarding

Only newly scanned, unique source posts are forwarded. The same verified source-post click point is reused. The context menu flow is `Forward` -> `Search` -> exact recipient -> Enter -> Enter. A confirmed pre-send failure may retry up to 3 times. Once sending might have happened, the outcome is recorded as `unknown` rather than risking a duplicate send. The scanner then moves to the next index. Duplicate source posts are not forwarded again.

If source scanning encounters the existing recoverable or system errors, its retry, skip, and resume policy is preserved. `Esc` cancels as in the original scanner.

## Branches and synchronization

- `main` is the stable download branch.
- `dev` is for development.

Reading and cloning either branch is public and does not require GitHub sign-in. Pushing commits still requires an authorized GitHub account and write access. The automatic push hook is configured locally on the development computer; it is not enabled by a normal public clone. See [the Git workflow](docs/GITHUB_WORKFLOW.md).
