# Giveaway Helper v1.5 (Windows)

Portable standalone copy of the proven Giveaway_0_2 Scanner, with one additional Forward step. **No code is imported from Giveaway_0_2**.

## Setup

1. Install AutoHotkey **v2**, Python 3 (with the Windows `py -3` launcher), AyuGram, and the Python packages:
   `py -3 -m pip install -r requirements.txt` and `py -3 -m pip install -r Scripts/python/requirements_ocr.txt`.
   Tesseract OCR executable and English/Russian language data may also be needed for Scanner OCR fallbacks.
2. Open `Input/name_of_channel.txt` and replace the placeholder with **exactly one** intended recipient chat/channel name. Do not include extra lines.
3. In `config.ini`, check `[Scan] ChatId`, `StartIndex`, `MaxIndicesPerRun`; `AyuGramPath` may be left blank for auto-discovery. `OpenInEdge=no` uses direct Telegram deep links without browser dependency.
4. On Windows, double-click `Run_Helper.ahk`. It opens/activates AyuGram and resumes from `Data/scan_state.json` if present.
5. Results: `Output/messages.csv` (existing seven columns), `Data/scan.db` (`forward_status` nullable field), and logs under `Logs/`.

## Forward

Only newly scanned, unique source posts are forwarded. The same verified source-post click point is reused. Context menu `Forward` → `Search` → exact recipient → Enter → Enter. A confirmed pre-send failure may retry up to **3** times. Once Send might have happened, outcome is recorded `unknown` rather than risking a second send. Scanner moves to the next index. Duplicate source posts are not forwarded again.

If source scanning itself encounters the existing recoverable/system errors, its original retry/skip/resume policy is preserved. `Esc` cancels as in the original scanner.

## Portability / scope

The project root is derived from the location of `01_link_scanner.py` / AHK launcher, **not** from `C:\Users\junos`, OneDrive or Giveaway_0_2. The new project can be relocated on a Windows machine, provided its dependencies and a logged-in AyuGram are installed. GUI UIA/OCR recognition still depends on the app version, language and DPI. No GUI/runtime tests were performed in building this archive.

AyuGram/Telegram may restrict forwarding in some channels or posts; such failures are logged and skipped.

## Private GitHub workflow

See docs/GITHUB_WORKFLOW.md for branch and sync rules. The ready-to-copy Codex prompts for a clean second-PC install and safe updates are in docs/CODEX_INSTALL_SECOND_PC.md and docs/CODEX_UPDATE_SECOND_PC.md. Personal config, recipient and runtime data stay local and are ignored by Git.
