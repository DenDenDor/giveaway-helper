"""Small optional Forward step for Giveaway_Helper.

Uses the original Scanner's validated source-post screen point. No new UI
framework, database or production actions outside the existing AyuGram window.
"""
from __future__ import annotations

import re
import time
import unicodedata
from pathlib import Path
from typing import Callable

import cv2
import numpy as np
from PIL import ImageGrab
from pywinauto import Desktop
from pywinauto.keyboard import send_keys

_FORWARD_LABELS = {"forward", "forward...", "переслать", "переслать..."}
_SEARCH_WORDS = {"search", "поиск"}
_FORWARD_TITLES = ("forward to", "переслать", "пересылка")
# Two original-size templates of the same search field. The first is from the
# earlier screenshot, the second from the later screenshot: font/rendering differs.
# Neither is sufficient alone; do not lower matching threshold indiscriminately.
_SEARCH_ANCHORS = (
    Path(__file__).resolve().parent / "assets" / "forward_search_anchor.png",
    Path(__file__).resolve().parent / "assets" / "forward_search_anchor_current.png",
)


def _normal(value: str) -> str:
    return " ".join(str(value).strip().casefold().split())


def _recipient_key(value: str) -> str:
    """Normalize a title for UI matching when the UI/OCR omits emoji."""
    return " ".join("".join(
        ch for ch in str(value).casefold()
        if unicodedata.category(ch)[0] in {"L", "N"} or ch.isspace()
    ).split())


def _recipient_from_file() -> str:
    """Always use the latest, exact one-line recipient from this Helper's Input.

    This is relative to helper_forward.py, never the source Giveaway_0_2
    location or the Windows account name. UTF-8 BOM is supported.
    """
    path = Path(__file__).resolve().parents[2] / "Input" / "name_of_channel.txt"
    lines = [line.strip() for line in path.read_text(encoding="utf-8-sig").splitlines()
             if line.strip()]
    if len(lines) != 1 or lines[0] == "REPLACE_WITH_EXACT_CHAT_NAME":
        raise ValueError("Input/name_of_channel.txt needs one real chat name")
    return lines[0]


def _type_supplementary_unicode(char: str) -> None:
    """Send one non-BMP Unicode character as UTF-16 key events on Windows.

    VK_PACKET typing is already reliable for Cyrillic/BMP in v1.4. For emoji
    beyond U+FFFF, Windows expects both UTF-16 surrogate code units in order.
    No clipboard, layout change or fake physical keyboard is involved.
    """
    import ctypes
    from ctypes import wintypes

    if len(char) != 1 or ord(char) <= 0xFFFF:
        raise ValueError("Expected a single non-BMP Unicode character")

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG), ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class INPUT_UNION(ctypes.Union):
        _fields_ = [
            ("ki", KEYBDINPUT), ("mi", MOUSEINPUT), ("hi", HARDWAREINPUT),
        ]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", INPUT_UNION)]

    key_events = []
    data = char.encode("utf-16-le")
    for i in range(0, len(data), 2):
        unit = int.from_bytes(data[i:i + 2], "little")
        for flags in (0x0004, 0x0004 | 0x0002):  # UNICODE down, UNICODE up
            event = INPUT()
            event.type = 1  # INPUT_KEYBOARD
            event.u.ki = KEYBDINPUT(0, unit, flags, 0, 0)
            key_events.append(event)
    send_input = ctypes.windll.user32.SendInput
    send_input.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
    send_input.restype = wintypes.UINT
    event_array = (INPUT * len(key_events))(*key_events)
    result = send_input(len(event_array), event_array, ctypes.sizeof(INPUT))
    if result != len(event_array):
        raise OSError(f"Windows SendInput delivered {result}/{len(event_array)} events")


def _window_box(window) -> tuple[int, int, int, int]:
    box = window.rectangle()
    return int(box.left), int(box.top), int(box.right), int(box.bottom)


def _in_window(box, parent: tuple[int, int, int, int]) -> bool:
    l, t, r, b = box
    pl, pt, pr, pb = parent
    return l >= pl and r <= pr and t >= pt and b <= pb and r > l and b > t


def _ui_controls(window, kind: str | None = None):
    try:
        return window.descendants(control_type=kind) if kind else window.descendants()
    except Exception:
        return []


def _rect(control):
    try:
        b = control.rectangle()
        return int(b.left), int(b.top), int(b.right), int(b.bottom)
    except Exception:
        return None


def _text(control) -> str:
    try:
        return _normal(control.window_text())
    except Exception:
        return ""


def _ocr_words(bounds: tuple[int, int, int, int]):
    """Existing OCR dependency; read current screen only, don't save images."""
    try:
        import pytesseract
        from pytesseract import Output
        l, t, r, b = bounds
        shot = ImageGrab.grab(bbox=(l, t, r, b))
        data = pytesseract.image_to_data(
            shot.resize((shot.width * 2, shot.height * 2)),
            lang="rus+eng", config="--psm 11", output_type=Output.DICT,
        )
        for i, word in enumerate(data.get("text", [])):
            word = _normal(word).strip(" .:…")
            if not word:
                continue
            try:
                confidence = float(data["conf"][i])
            except (TypeError, ValueError, KeyError):
                confidence = -1
            if confidence < 35:
                continue
            yield (word,
                   l + int(data["left"][i] / 2),
                   t + int(data["top"][i] / 2),
                   max(1, int(data["width"][i] / 2)),
                   max(1, int(data["height"][i] / 2)))
    except Exception:
        return


def _click_forward_menu(window, point, click, log) -> bool:
    parent = _window_box(window)
    px, py = map(int, point)
    for menu in _ui_controls(window, "MenuItem") + _desktop_menu_items():
        if _text(menu).strip(" .:…") not in _FORWARD_LABELS:
            continue
        rect = _rect(menu)
        if not rect or not _in_window(rect, parent):
            continue
        if abs((rect[0] + rect[2]) // 2 - px) > 540 or abs((rect[1] + rect[3]) // 2 - py) > 430:
            continue
        try:
            menu.click_input()
        except Exception:
            click(button="left", coords=((rect[0]+rect[2])//2, (rect[1]+rect[3])//2))
        log("HELPER FORWARD menu=UIA")
        return True
    pl, pt, pr, pb = parent
    region = (max(pl, px - 440), max(pt, py - 400),
              min(pr, px + 460), min(pb, py + 400))
    for word, x, y, w, h in _ocr_words(region):
        if word in _FORWARD_LABELS:
            click(button="left", coords=(x+w//2, y+h//2))
            log("HELPER FORWARD menu=OCR")
            return True
    return False


def _desktop_menu_items():
    try:
        return Desktop(backend="uia").descendants(control_type="MenuItem")
    except Exception:
        return []


def _find_search_field(window, click, log) -> bool:
    bounds = _window_box(window)
    l, t, r, b = bounds
    width, height = r-l, b-t

    # First: recognize the actual magnifier + Search in the Forward popup.
    # The same control can render slightly differently even at identical DPI.
    # Use both user-provided screenshot templates; keep a strict threshold.
    area = (l + int(width*.25), t + int(height*.02),
            l + int(width*.77), t + int(height*.30))
    try:
        shot = np.asarray(ImageGrab.grab(bbox=area))
        image = cv2.cvtColor(shot, cv2.COLOR_RGB2GRAY)
        best = (0.0, None, None)
        for anchor in _SEARCH_ANCHORS:
            template = cv2.imread(str(anchor), cv2.IMREAD_GRAYSCALE)
            if template is None:
                log(f"HELPER FORWARD WARN search_anchor_missing file={anchor.name}")
                continue
            for scale in (1.0, .95, 1.05, .90, 1.10, .85, 1.15):
                scaled = cv2.resize(template, None, fx=scale, fy=scale,
                                    interpolation=cv2.INTER_CUBIC)
                th, tw = scaled.shape
                if th > image.shape[0] or tw > image.shape[1]:
                    continue
                score_map = cv2.matchTemplate(image, scaled, cv2.TM_CCOEFF_NORMED)
                _, score, _, (px, py) = cv2.minMaxLoc(score_map)
                if score > best[0]:
                    best = (score, (px, py, tw, th), anchor.name)
        score, match, anchor_name = best
        log(f"HELPER FORWARD search_visual_best score={score:.3f} "
            f"template={anchor_name or 'none'}")
        if match is not None and score >= .84:
            px, py, tw, th = match
            # Click well inside editable field to the right of magnifier.
            click(button="left", coords=(area[0]+px+int(tw*.90),
                                         area[1]+py+th//2))
            log(f"HELPER FORWARD search=visual_magnifier score={score:.3f} "
                f"template={anchor_name}")
            return True
    except Exception as exc:
        log(f"HELPER FORWARD search_visual_unavailable type={type(exc).__name__}")

    # UIA fallback: search/edit in top-center popup, not the sidebar or composer.
    candidates = []
    for control in _ui_controls(window):
        rect = _rect(control)
        if not rect or not _in_window(rect, bounds):
            continue
        kind = str(getattr(getattr(control, "element_info", None), "control_type", ""))
        if kind not in {"Edit", "ComboBox"}:
            continue
        cx, cy = (rect[0]+rect[2])//2, (rect[1]+rect[3])//2
        if not (l + width*.25 < cx < l + width*.77 and
                t + height*.02 < cy < t + height*.30):
            continue
        label = _text(control)
        rank = (1 if any(x in label for x in _SEARCH_WORDS) else 0,
                -(cy - t), rect[2]-rect[0])
        candidates.append((rank, cx, cy))
    if candidates:
        _, x, y = max(candidates)
        click(button="left", coords=(x, y))
        log("HELPER FORWARD search=UIA")
        return True

    # Last fallback: OCR in precisely the same top-center popup region.
    for word, x, y, w, h in _ocr_words(area):
        if word in _SEARCH_WORDS:
            click(button="left", coords=(x + w + 35, y + h//2))
            log("HELPER FORWARD search=OCR")
            return True
    return False


def _recipient_visible(window, recipient: str) -> bool:
    target = _normal(recipient)
    target_core = _recipient_key(recipient)
    if len(target_core) < 3:
        return False
    l, t, r, b = _window_box(window)
    matches = set()
    for control in _ui_controls(window):
        rect = _rect(control)
        if not rect or not _in_window(rect, (l, t, r, b)):
            continue
        cx = (rect[0]+rect[2])//2
        cy = (rect[1]+rect[3])//2
        if not (l + (r-l)*.29 < cx < l + (r-l)*.91 and
                t + (b-t)*.14 < cy < t + (b-t)*.86):
            continue
        label = _text(control)
        if label == target or _recipient_key(label) == target_core:
            matches.add((cx//18, cy//18))
    if len(matches) == 1:
        return True
    if len(matches) > 1:
        return False  # ambiguous matches; never blindly send
    # Telegram's OCR/accessible label may omit the purple-heart emoji.
    area = (l + int((r-l)*.27), t + int((b-t)*.15),
            l + int((r-l)*.92), t + int((b-t)*.86))
    words = [x[0] for x in _ocr_words(area)]
    return bool(target_core and target_core in _recipient_key(" ".join(words)))


def _forward_dialog_visible(window) -> bool:
    labels = []
    for control in _ui_controls(window):
        try:
            if not control.is_visible():
                continue
        except Exception:
            continue
        label = _text(control)
        if label:
            labels.append(label)
    return any(any(title in label for title in _FORWARD_TITLES)
               for label in labels)


def _close_forward_dialog(window, log) -> bool:
    """Only close an explicitly visible Cancel/Close button, never press Esc."""
    bounds = _window_box(window)
    l,t,r,b = bounds
    for control in _ui_controls(window, "Button"):
        if _text(control) not in {"cancel", "отмена", "close", "закрыть"}:
            continue
        rect = _rect(control)
        if not rect or not _in_window(rect, bounds):
            continue
        cx, cy = (rect[0]+rect[2])//2, (rect[1]+rect[3])//2
        if not (l + (r-l)*.25 < cx < l+(r-l)*.92 and
                t + (b-t)*.10 < cy < t+(b-t)*.99):
            continue
        try:
            control.click_input()
            time.sleep(.2)
            log("HELPER FORWARD dialog_cancelled")
            return True
        except Exception:
            continue
    # Qt Telegram sometimes omits footer buttons from UIA. OCR "Cancel" only
    # in the bottom-middle of Forward to; never synthesize Esc (user stop key).
    area = (l + int((r-l)*.22), t + int((b-t)*.70),
            l + int((r-l)*.78), t + int((b-t)*.99))
    for word, x, y, w, h in _ocr_words(area):
        if word in {"cancel", "отмена"}:
            click(button="left", coords=(x+w//2, y+h//2))
            time.sleep(.2)
            log("HELPER FORWARD dialog_cancelled=OCR")
            return True
    return False


def _one_attempt(window, point, recipient, *, log, click, check_cancel) -> str:
    """Return retry only BEFORE any send, or sent/unknown afterwards."""
    check_cancel()
    try:
        window.set_focus()
    except Exception:
        pass
    click(button="right", coords=point)
    time.sleep(.28)
    if not _click_forward_menu(window, point, click, log):
        log("HELPER FORWARD WARN menu_forward_missing")
        return "retry"
    time.sleep(.55)
    if not _find_search_field(window, click, log):
        log("HELPER FORWARD WARN search_missing; no_send")
        return "retry" if _close_forward_dialog(window, log) else "unknown"
    # Type the FULL, unchanged configured chat name, including spaces, case
    # and emoji. _recipient_key() is only for matching OCR/UIA result labels.
    query = recipient
    check_cancel()
    time.sleep(.18)  # let the Search field receive focus after the click
    send_keys("^a")
    time.sleep(.08)
    for char in query:
        check_cancel()
        if ord(char) > 0xFFFF:
            _type_supplementary_unicode(char)
        else:
            send_keys(char, with_spaces=True, vk_packet=True)
        time.sleep(.07)
    log(f"HELPER FORWARD search_keyboard_typed chars={len(query)}")
    time.sleep(.75)
    if not _recipient_visible(window, recipient):
        log("HELPER FORWARD WARN recipient_not_confirmed; no_send")
        return "retry" if _close_forward_dialog(window, log) else "unknown"
    check_cancel()
    send_keys("{ENTER}")  # choose matching recipient
    time.sleep(.35)
    # After this point, a network send is possible. Never retry blindly.
    send_keys("{ENTER}")  # send forwarded message
    time.sleep(.75)
    if _forward_dialog_visible(window):
        log("HELPER FORWARD WARN dialog_still_visible_after_send")
        return "unknown"
    log("HELPER FORWARD sent_dialog_closed")
    return "sent"


def forward_original_post(window, point: tuple[int, int], recipient: str, *,
                          log: Callable[[str], None], click, check_cancel) -> str:
    """At most 3 pre-send retries. No extra DB, no uncontrolled resends."""
    if not point or len(point) != 2:
        return "failed"
    # The scanner receives a recipient cached at startup. Reload the file
    # immediately before EACH post so later user edits take effect without
    # restarting or accidentally sending to the previous destination.
    try:
        configured_recipient = _recipient_from_file()
    except (OSError, UnicodeError, ValueError) as exc:
        log(f"HELPER FORWARD WARN recipient_file_invalid error={type(exc).__name__}; no_send")
        return "failed"
    if configured_recipient != recipient:
        log("HELPER FORWARD recipient_reloaded_from_file changed=yes")
    recipient = configured_recipient
    log(f"HELPER FORWARD recipient_from_file chars={len(recipient)}")
    for attempt in range(1, 4):
        log(f"HELPER FORWARD START attempt={attempt}/3")
        try:
            status = _one_attempt(window, point, recipient, log=log,
                                  click=click, check_cancel=check_cancel)
        except Exception as exc:
            # The exception might have occurred after the send Enter.
            log(f"HELPER FORWARD WARN exception={type(exc).__name__} detail={exc!r}")
            return "unknown"
        if status != "retry":
            return status
        if attempt < 3:
            time.sleep(.3)
    log("HELPER FORWARD FAILED three_confirmed_pre_send_attempts")
    return "failed"
