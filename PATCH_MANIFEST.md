# Giveaway_Helper v1.5 — PATCH MANIFEST

## Scope
Create a standalone sibling `Giveaway_Helper/` directory; do not modify any existing Giveaway_0_2 source files.

## Provenance and changes
- Source scanner, dependencies and 8 PNG copied from `Giveaway_Helper_Complete_Source_20261210_144822.zip`.
- Existing CSV schema (7 columns), resume, dedup and source-navigation flow preserved.
- `01_link_scanner.py`: minimal Forward hook, recipient read, one nullable SQLite `forward_status`, portable AyuGram lookup.
- v1.1: persistent check of existing `forward_status` before Forward; set durable `unknown` before UI action to prevent repeat on crash before resume_index. No extra DB.
- v1.2: visual Search anchor from user screenshot (magnifier + Search), fix top-of-dialog ROI, allow recipient match without emoji, keep main launcher visible in tray and physical Esc 130.
- v1.3: second Search template from the latest screenshot, best-of-two match with 0.84 confidence gate and diagnostic best-score logging.
- v1.4: type configured recipient name using individual Windows keyboard Unicode events (pywinauto VK_PACKET); remove clipboard Ctrl+V dependence. No change to source scanner or Forward retry/send decisions.
- v1.5: reload Input/name_of_channel.txt for every Forward, type the full name including case, spaces and emoji; use UTF-16 SendInput for non-BMP characters, preserve VK_PACKET for Cyrillic. Do not edit SQLite, scanner or other modules.
- New `Scripts/python/helper_forward.py`: Forward -> Search -> Enter -> Enter, up to 3 safe pre-send retries, unknown on ambiguous outcome.
- Main AHK `Run_Helper.ahk` stays visible in system tray with ESC and Stop menu; inner AHK hides its duplicate icon. Local config.ini, Input/name_of_channel.txt and README stay user-editable.
- No additional GUI, EXE, Git, Telegram sessions, Legacy or original production code.
- v1.2 patch does not change installed `config.ini`, `Input/name_of_channel.txt`, any SQLite or JSON runtime state by itself. A separate one-time recovery of the user-confirmed failed post is done by Codex with backups and exact index validation.

## Source integrity

- `Scripts/python/_core.py`: unchanged, sha256 `cf0684b89213ef7c281a71ca2c70b0f1f1cde966ac0fda24c23dd31fc8bcf8e3`
- `Scripts/python/atomic_write_retry.py`: unchanged, sha256 `cbdd5ca5adcdb0b97d4bb216c966702884d870680f62645332f7fc405a02cdc1`
- `Scripts/ahk/01_link_scanner.ahk`: unchanged, sha256 `e2e7a23a44b8c6725484e1db8581d08ea9925424f45a3badea447683df59dda2`
- `Scripts/ahk/_common.ahk`: unchanged, sha256 `a93086eddf9897b5971da2dab01429b51827a7ea800c1ffe34965bf3f04f20e3`
- `requirements.txt`: unchanged, sha256 `989974c9452ee66412eb70cca5ac520da4fa400db0c4dd3d9abfab12fa0fe530`
- `Scripts/python/requirements_ocr.txt`: unchanged, sha256 `b662b6628bc4ae5acb50a19d3777ede6666db2f948272ce82066bcfd16b5ff52`
- `Scripts/python/assets/message_doesnt_exist_toast.png`: unchanged, sha256 `43d2635bfa2b588234c6512c453c402b7e66be5fd689454433897fa0f99db5ed`
- `Scripts/python/assets/copy_post_link_icon.png`: unchanged, sha256 `042b44f27a094cd0b2359845eb46140fdbbc2a97f87eb9cb6dc768794e20a81a`
- `Scripts/python/assets/hidden_account_tooltip_v29.png`: unchanged, sha256 `2fc09876fddb4edcfc0b67ab7f60b079c98e4eb3ab851d278cbe833fb48d0227`
- `Scripts/python/assets/forward_search_anchor.png` | 2352 bytes | sha256 `6db8188273330dfe6615b2ae3ad40c6616eca99818b5c0229e779ca5cd3367ba`
- `Scripts/python/assets/forward_search_anchor_current.png` | 2356 bytes | sha256 `4497e2db08ee3e998bd607a2cf5f345d9cf49d658dd5d9b0d8c01648ac5b91e6`
- `Scripts/python/assets/forwarded_from_template.png`: unchanged, sha256 `bb21f98583d78e873b34fe5ab5c57a08b5fddc604951666dbcdfa6359afed14f`
- `Scripts/python/assets/source_inaccessible_template.png`: unchanged, sha256 `3e7989c1299131a2f04cfbe281e6a9a793657066149c8db94ea69a7920bbf9b0`
- `Scripts/python/assets/hidden_account_tooltip.png`: unchanged, sha256 `cd9defdb829bb2761cb3e85e46045249f3f34842d19daf23087a381e5114b05a`
- `Scripts/python/assets/copy_text_icon.png`: unchanged, sha256 `73c1e05cc5581247d614ec0d4f9cc5280c7f752218dcc2664ffec043b8edfbba`
- `Scripts/python/assets/no_chat_selected_template.png`: unchanged, sha256 `a66babc347caf61eef7f858696606fdeef144a3d4b82f06f59c81638ae4809eb`

## Files (inside root `Giveaway_Helper/`)

- `Input/name_of_channel.txt` | 29 bytes | sha256 `3d966a820c0b327f55a36e671fc4df256ec7528cb98088d55111c51655a50ad7`
- `README.md` | 2267 bytes | sha256 `4d482e3af903200fe7b0fc3026a4c5a14d9e62da39e51678a353e5ffaa4e12b1`
- `Run_Helper.ahk` | 1106 bytes | sha256 `5e1dd5349ba0357d987f805f69cb673bca02bcba70adba6d06f63f055ccb8d0a`
- `Scripts/ahk/01_link_scanner.ahk` | 154 bytes | sha256 `2157523ab68d704b95962f6aa89d219b3f9169ba53f91df5f995bec6c66abd16`
- `Scripts/ahk/_common.ahk` | 318 bytes | sha256 `a93086eddf9897b5971da2dab01429b51827a7ea800c1ffe34965bf3f04f20e3`
- `Scripts/python/01_link_scanner.py` | 370827 bytes | sha256 `02c7cc79b1144fa1b52cfe619ee3ee6f1da07e8fdf1324c37b002ba9acbde39a`
- `Scripts/python/_core.py` | 881 bytes | sha256 `cf0684b89213ef7c281a71ca2c70b0f1f1cde966ac0fda24c23dd31fc8bcf8e3`
- `Scripts/python/assets/copy_post_link_icon.png` | 636 bytes | sha256 `042b44f27a094cd0b2359845eb46140fdbbc2a97f87eb9cb6dc768794e20a81a`
- `Scripts/python/assets/copy_text_icon.png` | 493 bytes | sha256 `73c1e05cc5581247d614ec0d4f9cc5280c7f752218dcc2664ffec043b8edfbba`
- `Scripts/python/assets/forwarded_from_template.png` | 996 bytes | sha256 `bb21f98583d78e873b34fe5ab5c57a08b5fddc604951666dbcdfa6359afed14f`
- `Scripts/python/assets/hidden_account_tooltip.png` | 2506 bytes | sha256 `cd9defdb829bb2761cb3e85e46045249f3f34842d19daf23087a381e5114b05a`
- `Scripts/python/assets/hidden_account_tooltip_v29.png` | 1963 bytes | sha256 `2fc09876fddb4edcfc0b67ab7f60b079c98e4eb3ab851d278cbe833fb48d0227`
- `Scripts/python/assets/message_doesnt_exist_toast.png` | 2332 bytes | sha256 `43d2635bfa2b588234c6512c453c402b7e66be5fd689454433897fa0f99db5ed`
- `Scripts/python/assets/no_chat_selected_template.png` | 9067 bytes | sha256 `a66babc347caf61eef7f858696606fdeef144a3d4b82f06f59c81638ae4809eb`
- `Scripts/python/assets/source_inaccessible_template.png` | 15765 bytes | sha256 `3e7989c1299131a2f04cfbe281e6a9a793657066149c8db94ea69a7920bbf9b0`
- `Scripts/python/atomic_write_retry.py` | 3558 bytes | sha256 `cbdd5ca5adcdb0b97d4bb216c966702884d870680f62645332f7fc405a02cdc1`
- `Scripts/python/helper_forward.py` | 17428 bytes | sha256 `7852ef21f1e284936b24460ab77d5b0869d0ba829f395c93261e9293766498c9`
- `Scripts/python/requirements_ocr.txt` | 92 bytes | sha256 `b662b6628bc4ae5acb50a19d3777ede6666db2f948272ce82066bcfd16b5ff52`
- `config.ini` | 8802 bytes | sha256 `f6e45756df11e3777a70ab6483fc2ca04549671e66fa445e336df1a11b200996`
- `requirements.txt` | 113 bytes | sha256 `989974c9452ee66412eb70cca5ac520da4fa400db0c4dd3d9abfab12fa0fe530`

## Validation
- Python AST parse PASS for all `.py`.
- All eight scanner PNG byte-identical to source.
- No GUI / production tests. AHK syntax not executed.
- Actual Telegram Forward UI requires a user-authorized real UI test.
- If Forward modal / recipient cannot be proven, log a warning and move on; never blindly repeat a possible send.

## v1.1 crash guard
- If a persisted forward_status exists for scan_index, never re-send it on resume.
- Persist unknown before first Forward UI action. Later overwrite with sent/failed/unknown.
- Trade-off: crash before the send may cause an unforwarded post to be skipped, rather than duplicate a possibly sent message.

## v1.2 visual Search and safe resume
- Search anchor is from the user-supplied screenshot; click within Search to the right of magnifier.
- In ambiguous pre-send failure, do not claim a sent result.
- The user-confirmed not-sent index can be requeued once with a local DB/state backup; never wipe the entire database.
- User-edited `config.ini` and `Input/name_of_channel.txt` are excluded from the v1.2 patch and preserved.

## v1.3 Forward Search: dual templates
- Retain the original V1.2 100x32 template and add a 100x32 variant cropped from the newest user's screenshot.
- Both screenshots pass matching above 0.98 when tested with their respective template; the same sole template was insufficient across screenshots.
- Strict 0.84 matching gate remains; no broad coordinate fallback or unrelated UI behavior changes.
- No changes to scanner resume, SQLite/CSV schema, source navigation, AHK tray/Esc, or user configuration.

## v1.4 keyboard typing in Forward Search
- Do not use the clipboard or Ctrl+V to enter the destination group name.
- Click the existing recognized Search field, Ctrl+A, then send individual Unicode keyboard events (VK_PACKET) for the normalized search text; this supports Cyrillic regardless of active keyboard layout.
- The purple-heart emoji is intentionally omitted from the search query, as before; the configured destination remains unchanged.
- Keep the existing recipient-confirmation gate, maximum three safe pre-send retries, and no retry of ambiguous post-send results.

## v1.5 exact recipient + Unicode emoji typing
- Read one nonempty UTF-8-sig line from Input/name_of_channel.txt before each Forward operation; never reuse stale startup recipient if file changed.
- Type the complete file value with original casing, spaces and emoji; keep _recipient_key only for tolerant confirmation of Telegram result labels.
- Preserve v1.4 keyboard typing for BMP/Cyrillic; supplement it with UTF-16 SendInput surrogate pairs for non-BMP emoji. No clipboard paste.
- Keep existing pre-send retries, recipient confirmation and post-send unknown protection. Runtime scan state is not changed by the patch.
