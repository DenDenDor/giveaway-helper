from __future__ import annotations

import configparser
import ctypes
import csv
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import traceback
import cv2
import numpy as np
from dataclasses import dataclass
from difflib import SequenceMatcher
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import psutil
import pyperclip
from PIL import Image, ImageGrab
from pywinauto import Desktop
from pywinauto.keyboard import send_keys
from pywinauto.mouse import click as _pywinauto_mouse_click

from _core import (
    DATA_DIR,
    LOGS_DIR,
    ROOT,
    ensure_dirs,
    now_iso,
    write_json,
)

CONFIG_PATH = ROOT / "config.ini"
STATE_PATH = DATA_DIR / "scan_state.json"
SCAN_LOG = LOGS_DIR / "01_link_scanner.log"
SCANNER_RUNS_DIR = LOGS_DIR / "scanner_runs"
_RUN_LOG_DIR: Path | None = None
_RUN_LOG_PATHS: dict[str, Path] = {}
_LOG_LOCK = threading.Lock()
SCAN_DB = DATA_DIR / "scan.db"
# V63: durable, manual-only per-index review queue (not production jobs).
DEFERRED_DB_V63 = DATA_DIR / "deferred_jobs.db"
V63_MAX_CONSECUTIVE_DEFERRALS = 4
_LAST_SCAN_UNCERTAIN_REASON_V63 = ""
PYTHON_ASSETS_DIR = Path(__file__).resolve().parent / "assets"
FULL_PIPELINE_SCHEMA_VERSION = 2
RECOVERABLE_UNCERTAIN_EXIT_CODE = 20
SCREEN_GRAB_MAX_ATTEMPTS = 3
SCREEN_GRAB_RETRY_DELAYS_SECONDS = (1.0, 1.5, 2.0)
INDEX_TIMEOUT_SECONDS = 180.0
SOURCE_POST_PROBE_MAX_ATTEMPTS = 3
SOURCE_POST_PROBE_ATTEMPT_TIMEOUT_SECONDS = 55.0
# V56: conservative soft budget for whole UIA snapshots. A single blocking
# Windows COM call cannot be preempted by this cooperative guard.
SOURCE_UIA_READ_BUDGET_SECONDS_V56 = 20.0
SOURCE_UIA_REMAINING_RESERVE_SECONDS_V56 = 28.0
SOURCE_FAST_TEXT_MIN_REFERENCE_CHARS = 30
SOURCE_FAST_TEXT_MIN_SCORE = 0.34
SOURCE_FAST_TEXT_MAX_LOG_CANDIDATES = 8

_SOURCE_V60_FORWARD_IMAGE: np.ndarray | None = None
_CURRENT_SCAN_INDEX: int | None = None
_CURRENT_INDEX_STARTED_AT: float | None = None
_CURRENT_INDEX_DEADLINE: float | None = None
_CURRENT_SOURCE_POST_PROBE_STARTED_AT: float | None = None
_CURRENT_SOURCE_POST_PROBE_DEADLINE: float | None = None
_CURRENT_SOURCE_POST_PROBE_ATTEMPT: int | None = None
_CURRENT_SOURCE_POST_PROBE_MAX_ATTEMPTS: int | None = None

NO_CHAT_SELECTED_PHRASES = (
    "select a chat to start messaging",
    "select a chat to start messaging.",
)


MISSING_PHRASES = (
    "message doesn't exist",
    "message does not exist",
    "message not found",
    "сообщение не существует",
    "такого сообщения нет",
)

FORWARDED_PATTERNS = (
    "forwarded from",
    "forwarded message from",
    "переслано от",
    "переслано из",
    "пересланное сообщение от",
)

COPY_TEXT_MENU_NAMES = (
    "copy text",
    "copy message text",
    "копировать текст",
    "копировать текст сообщения",
)

COPY_POST_LINK_MENU_NAMES = (
    "copy post link",
    "copy message link",
    "copy link",
    "копировать ссылку на пост",
    "копировать ссылку на сообщение",
    "копировать ссылку",
)

JOIN_WORDS = (
    "join",
    "вступить",
    "подписаться",
)

GENERIC_SOURCE_LABELS = {
    "sender",
    "author",
    "source",
    "channel",
    "forwarded from",
    "forwarded message from",
    "отправитель",
    "автор",
    "источник",
    "канал",
}

TME_RE = re.compile(
    r"(?i)(?:https?://)?t\.me/[A-Za-z0-9_+/.-]+"
)


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def cx(self) -> int:
        return (self.left + self.right) // 2

    @property
    def cy(self) -> int:
        return (self.top + self.bottom) // 2

    def contains_y(self, y: int) -> bool:
        return self.top <= y <= self.bottom

    def contains_point(
        self,
        x: int,
        y: int,
    ) -> bool:
        return (
            self.left <= x <= self.right
            and self.top <= y <= self.bottom
        )

    def intersects(self, other: "Rect") -> bool:
        return not (
            self.right <= other.left
            or self.left >= other.right
            or self.bottom <= other.top
            or self.top >= other.bottom
        )

    def clipped(self, other: "Rect") -> "Rect":
        return Rect(
            max(self.left, other.left),
            max(self.top, other.top),
            min(self.right, other.right),
            min(self.bottom, other.bottom),
        )

    def expanded(self, px: int) -> "Rect":
        return Rect(
            self.left - px,
            self.top - px,
            self.right + px,
            self.bottom + px,
        )


class RecoverableScannerUncertainError(RuntimeError):
    reason = "recoverable_uncertain"


class StaleMissingToastError(RecoverableScannerUncertainError):
    """The previous missing toast never cleared, so a fresh miss is unproven."""
    reason = "missing_toast_stale"


class ScreenGrabUnavailableError(RecoverableScannerUncertainError):
    reason = "screen_grab_failed"


class IndexTimeoutError(RecoverableScannerUncertainError):
    reason = "index_timeout"


class SourcePostProbeFailedError(RecoverableScannerUncertainError):
    reason = "source_post_probe_failed"


class SourceUiaReadBudgetError(RecoverableScannerUncertainError):
    """V56: UIA snapshot too slow / too little index time remains."""
    reason = "source_uia_read_budget"


class DuplicateSourcePostError(RuntimeError):
    def __init__(
        self,
        source_post_link: str,
        existing_index: int,
    ) -> None:
        super().__init__(
            "duplicate_source_post "
            + repr(source_post_link)
            + " existing_index="
            + str(existing_index)
        )
        self.source_post_link = source_post_link
        self.existing_index = int(existing_index)


def _current_index_text() -> str:
    return (
        str(_CURRENT_SCAN_INDEX)
        if _CURRENT_SCAN_INDEX is not None
        else "unknown"
    )


def _is_screen_grab_failed(exception: BaseException) -> bool:
    text = (str(exception) + " " + repr(exception)).casefold()
    return "screen grab failed" in text


def _index_elapsed_seconds() -> float:
    if _CURRENT_INDEX_STARTED_AT is None:
        return 0.0
    return max(0.0, time.perf_counter() - _CURRENT_INDEX_STARTED_AT)


def _source_post_probe_elapsed_seconds() -> float:
    if _CURRENT_SOURCE_POST_PROBE_STARTED_AT is None:
        return 0.0
    return max(
        0.0,
        time.perf_counter() - _CURRENT_SOURCE_POST_PROBE_STARTED_AT,
    )


def latch_index_payload_success(
    source_post_link: str,
    message_text: str,
) -> None:
    """
    Once the source post link and usable text were both acquired, the slow UI
    part of the index is complete. Do not let the 180-second UI watchdog turn
    that already-proven success into RECOVERABLE_UNCERTAIN while local metadata
    is being finalized.
    """
    global _CURRENT_INDEX_DEADLINE
    global _CURRENT_SOURCE_POST_PROBE_DEADLINE

    elapsed = _index_elapsed_seconds()
    _CURRENT_INDEX_DEADLINE = None
    _CURRENT_SOURCE_POST_PROBE_DEADLINE = None
    log(
        "INDEX SUCCESS LATCH V36 index="
        + _current_index_text()
        + " elapsed="
        + f"{elapsed:.3f}"
        + " text_len="
        + str(len(message_text))
        + " source_post="
        + repr(source_post_link)
        + " watchdog=disabled_after_payload"
    )


def check_index_timeout() -> None:
    now = time.perf_counter()

    if _CURRENT_INDEX_DEADLINE is not None and now >= _CURRENT_INDEX_DEADLINE:
        elapsed = _index_elapsed_seconds()
        log(
            "INDEX_TIMEOUT index="
            + _current_index_text()
            + " elapsed="
            + f"{elapsed:.3f}"
        )
        raise IndexTimeoutError("index_timeout")

    if (
        _CURRENT_SOURCE_POST_PROBE_DEADLINE is not None
        and now >= _CURRENT_SOURCE_POST_PROBE_DEADLINE
    ):
        elapsed = _source_post_probe_elapsed_seconds()
        attempt = _CURRENT_SOURCE_POST_PROBE_ATTEMPT
        max_attempts = _CURRENT_SOURCE_POST_PROBE_MAX_ATTEMPTS
        log(
            "SOURCE_POST_PROBE LOCAL_TIMEOUT index="
            + _current_index_text()
            + " attempt="
            + str(attempt if attempt is not None else "unknown")
            + "/"
            + str(max_attempts if max_attempts is not None else "unknown")
            + " elapsed="
            + f"{elapsed:.3f}"
            + " timeout_seconds="
            + f"{SOURCE_POST_PROBE_ATTEMPT_TIMEOUT_SECONDS:.1f}"
        )
        raise SourcePostProbeFailedError("source_post_probe_failed")


def sleep_with_index_timeout(seconds: float) -> None:
    deadline = time.perf_counter() + max(0.0, float(seconds))
    while True:
        check_index_timeout()
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            return
        time.sleep(min(remaining, 0.25))


def capture_with_screen_grab_retry(action):
    last_exception: BaseException | None = None
    for attempt in range(1, SCREEN_GRAB_MAX_ATTEMPTS + 1):
        check_index_timeout()
        try:
            image = action()
            if attempt > 1:
                log(
                    "SCREEN_GRAB_RECOVERED index="
                    + _current_index_text()
                    + " attempt="
                    + str(attempt)
                )
            return image
        except Exception as exception:
            if not _is_screen_grab_failed(exception):
                raise
            last_exception = exception
            log(
                "SCREEN_GRAB_RETRY index="
                + _current_index_text()
                + " attempt="
                + str(attempt)
                + "/"
                + str(SCREEN_GRAB_MAX_ATTEMPTS)
            )
            if attempt >= SCREEN_GRAB_MAX_ATTEMPTS:
                break
            delay_index = min(
                attempt - 1,
                len(SCREEN_GRAB_RETRY_DELAYS_SECONDS) - 1,
            )
            sleep_with_index_timeout(
                SCREEN_GRAB_RETRY_DELAYS_SECONDS[delay_index]
            )

    log("SCREEN_GRAB_UNAVAILABLE index=" + _current_index_text())
    raise ScreenGrabUnavailableError("screen_grab_failed") from last_exception


def rect_of(control) -> Rect | None:
    try:
        rect = control.rectangle()
        result = Rect(
            int(rect.left),
            int(rect.top),
            int(rect.right),
            int(rect.bottom),
        )
        if result.width <= 0 or result.height <= 0:
            return None
        return result
    except Exception:
        return None


def _win32_mouse_click(
    button: str,
    coords: tuple[int, int],
) -> None:
    """
    V23 low-level fallback if pywinauto temporarily claims there is no active
    desktop while the interactive desktop is actually visible.
    """
    x, y = coords

    user32 = ctypes.windll.user32

    if not user32.SetCursorPos(
        int(x),
        int(y),
    ):
        raise RuntimeError(
            "Win32 SetCursorPos failed."
        )

    if button == "right":
        down_flag = 0x0008
        up_flag = 0x0010
    else:
        down_flag = 0x0002
        up_flag = 0x0004

    user32.mouse_event(
        down_flag,
        0,
        0,
        0,
        0,
    )
    time.sleep(0.025)
    user32.mouse_event(
        up_flag,
        0,
        0,
        0,
        0,
    )


def mouse_click(
    button: str = "left",
    coords: tuple[int, int] = (0, 0),
    **kwargs,
) -> None:
    global _V66_LAST_MOUSE_CLICK
    if isinstance(coords, (tuple, list)) and len(coords) == 2:
        _V66_LAST_MOUSE_CLICK = (int(coords[0]), int(coords[1]), time.monotonic())
    try:
        _pywinauto_mouse_click(
            button=button,
            coords=coords,
            **kwargs,
        )
        return

    except RuntimeError as exception:
        message = str(
            exception
        ).casefold()

        if (
            "no active desktop"
            not in message
        ):
            raise

        log(
            "MOUSE FALLBACK V23 "
            f"button={button!r} "
            f"coords={coords!r} "
            f"reason={exception!r}"
        )

        _win32_mouse_click(
            button,
            coords,
        )


def _physical_escape_watcher() -> None:
    """
    V23: physical Esc is a user cancellation command.

    Old scanner-generated Escape keystrokes have been removed, so this watcher
    cannot cancel the scanner because of its own UI cleanup.
    """
    if os.name != "nt":
        return

    user32 = ctypes.windll.user32
    VK_ESCAPE = 0x1B

    was_down = False

    while True:
        try:
            down = bool(
                user32.GetAsyncKeyState(
                    VK_ESCAPE
                )
                & 0x8000
            )
        except Exception:
            return

        if (
            down
            and not was_down
        ):
            try:
                log(
                    "USER CANCELLED ESC V23"
                )
            finally:
                # Exit code 130 is recognized by the AHK orchestrator as a
                # clean user cancellation.
                os._exit(130)

        was_down = down
        time.sleep(0.045)


def start_physical_escape_watcher() -> None:
    if os.name != "nt":
        return

    thread = threading.Thread(
        target=_physical_escape_watcher,
        name="giveaway-esc-watcher",
        daemon=True,
    )
    thread.start()



def normalized_text(value: str) -> str:
    return " ".join(
        str(value).split()
    ).strip()


def _append_log_line(
    path: Path,
    line: str,
) -> None:
    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    with path.open(
        "a",
        encoding="utf-8-sig",
    ) as stream:
        stream.write(
            line
        )
        stream.flush()


def init_split_logs_v29() -> None:
    """
    V29 log layout.

    Logs\\01_link_scanner.log:
        concise summary for the CURRENT/LATEST run.

    Logs\\scanner_runs\\YYYYMMDD_HHMMSS\\:
        summary.log
        forward.log
        probe.log
        errors.log

    The old giant pre-V29 01_link_scanner.log is archived once.
    """
    global _RUN_LOG_DIR
    global _RUN_LOG_PATHS

    ensure_dirs()

    SCANNER_RUNS_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    stamp = datetime.now().strftime(
        "%Y%m%d_%H%M%S"
    )

    run_dir = (
        SCANNER_RUNS_DIR
        / stamp
    )

    suffix = 1

    while run_dir.exists():
        run_dir = (
            SCANNER_RUNS_DIR
            / (
                stamp
                + "_"
                + str(suffix)
            )
        )
        suffix += 1

    run_dir.mkdir(
        parents=True,
        exist_ok=False,
    )

    # Preserve the huge legacy file once rather than silently deleting it.
    if (
        SCAN_LOG.exists()
        and SCAN_LOG.stat().st_size > 0
    ):
        legacy_path = (
            SCANNER_RUNS_DIR
            / (
                "legacy_01_link_scanner_before_v29_"
                + stamp
                + ".log"
            )
        )

        try:
            SCAN_LOG.replace(
                legacy_path
            )
        except OSError:
            # If OneDrive temporarily prevents rename, copy and then truncate.
            shutil.copy2(
                SCAN_LOG,
                legacy_path,
            )

    # Root log now means "latest concise summary".
    SCAN_LOG.write_text(
        "",
        encoding="utf-8",
    )

    _RUN_LOG_DIR = run_dir
    _RUN_LOG_PATHS = {
        "summary": (
            run_dir
            / "summary.log"
        ),
        "forward": (
            run_dir
            / "forward.log"
        ),
        "probe": (
            run_dir
            / "probe.log"
        ),
        "errors": (
            run_dir
            / "errors.log"
        ),
    }


def _log_bucket_v29(
    message: str,
) -> str:
    upper = message.upper()

    if (
        upper.startswith(
            (
                "DEBUG ",
                "UNCERTAIN ",
                "STOP ",
                "FATAL ",
            )
        )
        or " ERROR" in upper
        or upper.startswith(
            "ERROR "
        )
        or "_ERROR=" in upper
        or "LOAD_ERROR=" in upper
        or "VISUAL_ERROR=" in upper
    ):
        return "errors"

    if upper.startswith(
        (
            "FORWARD ",
            "SOURCE TRANSITION ",
            "HIDDEN SOURCE ",
            "SOURCE INACCESSIBLE ",
            "SPECIAL GIVEAWAY ",
            "SKIP_HIDDEN",
            "SKIPPED_HIDDEN",
            "SKIP_SOURCE_INACCESSIBLE",
            "SKIPPED_SOURCE_INACCESSIBLE",
            "SKIP_SPECIAL_GIVEAWAY",
            "SKIPPED_SPECIAL_GIVEAWAY",
        )
    ):
        return "forward"

    return "probe"


def _is_summary_log_v29(
    message: str,
) -> bool:
    upper = message.upper()

    return upper.startswith(
        (
            "=== START",
            "=== END",
            "AYUGRAM CONNECT",
            "CHECK ",
            "FOUND ",
            "MISSING ",
            "SKIP_",
            "SKIPPED_",
            "DUPLICATE ",
            "CSV DEDUP",
            "HIDDEN SOURCE DETECTED",
            "SOURCE INACCESSIBLE DETECTED",
            "SPECIAL GIVEAWAY DETECTED",
            "DEBUG ",
            "UNCERTAIN ",
            "STOP ",
            "FATAL ",
            "USER CANCELLED",
        )
    )


def log(message: str) -> None:
    ensure_dirs()

    line = (
        datetime.now().strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        + " | "
        + message
        + "\n"
    )

    with _LOG_LOCK:
        # Before main() initializes per-run logging, keep backward-compatible
        # fallback behavior.
        if not _RUN_LOG_PATHS:
            _append_log_line(
                SCAN_LOG,
                line,
            )
            return

        bucket = _log_bucket_v29(
            message
        )

        _append_log_line(
            _RUN_LOG_PATHS[
                bucket
            ],
            line,
        )

        if _is_summary_log_v29(
            message
        ):
            _append_log_line(
                _RUN_LOG_PATHS[
                    "summary"
                ],
                line,
            )

            _append_log_line(
                SCAN_LOG,
                line,
            )

def helper_ayugram_exe() -> Path:
    """Resolve AyuGram without depending on the current Windows username."""
    for proc in psutil.process_iter(["name", "exe"]):
        try:
            if (proc.info.get("name") or "").casefold() == "ayugram.exe":
                exe = proc.info.get("exe")
                if exe and Path(exe).is_file():
                    return Path(exe)
        except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
            pass
    candidates = [
        ROOT / "AyuGram" / "AyuGram.exe",
        Path.home() / "Downloads" / "AyuGram" / "AyuGram.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "AyuGram" / "AyuGram.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "AyuGram" / "AyuGram.exe",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return ROOT / "AyuGram" / "AyuGram.exe"


def load_config() -> dict[str, Any]:
    # interpolation=None is critical because config contains %USERPROFILE%.
    parser = configparser.ConfigParser(
        interpolation=None
    )
    parser.read(
        CONFIG_PATH,
        encoding="utf-8-sig",
    )

    scan = parser["Scan"]
    output = parser["Output"]

    def integer(
        key: str,
        default: int,
    ) -> int:
        try:
            return scan.getint(
                key,
                fallback=default,
            )
        except Exception:
            return default

    ayugram_raw = scan.get("AyuGramPath", "", raw=True).strip()
    ayugram_path = (
        Path(os.path.expandvars(ayugram_raw))
        if ayugram_raw else helper_ayugram_exe()
    )

    edge_raw = scan.get(
        "EdgePath",
        "",
        raw=True,
    ).strip()

    edge_path = (
        Path(
            os.path.expandvars(
                edge_raw
            )
        )
        if edge_raw
        else None
    )

    max_indices = integer(
        "MaxIndicesPerRun",
        0,
    )

    return {
        "chat_id": scan.get(
            "ChatId",
            "3684203985",
            raw=True,
        ).strip(),
        "start_index": integer(
            "StartIndex",
            12906,
        ),
        "missing_stop": max(
            1,
            integer(
                "ConsecutiveMissingStop",
                4,
            ),
        ),
        "max_indices": max_indices if max_indices > 0 else None,
        "open_in_edge": scan.getboolean(
            "OpenInEdge",
            fallback=True,
        ),
        "edge_delay": integer(
            "EdgeNavigationDelayMs",
            600,
        ) / 1000.0,
        "ayugram_delay": integer(
            "AyuGramOpenDelayMs",
            1500,
        ) / 1000.0,
        "settle_delay": integer(
            "AyuGramSettleDelayMs",
            850,
        ) / 1000.0,
        "missing_timeout": integer(
            "MissingDetectionTimeoutMs",
            2200,
        ) / 1000.0,
        "forward_delay": integer(
            "ForwardNavigationDelayMs",
            1700,
        ) / 1000.0,
        "context_delay": integer(
            "ContextMenuDelayMs",
            450,
        ) / 1000.0,
        "forward_right_inset": integer(
            "ForwardClickRightInsetPx",
            8,
        ),
        "chat_left_percent": integer(
            "ChatLeftPercent",
            30,
        ),
        "chat_top_percent": integer(
            "ChatTopPercent",
            9,
        ),
        "chat_right_percent": integer(
            "ChatRightPercent",
            99,
        ),
        "chat_bottom_percent": integer(
            "ChatBottomPercent",
            90,
        ),
        "white_min": integer(
            "WhitePixelMin",
            238,
        ),
        "white_spread": integer(
            "WhitePixelSpread",
            18,
        ),
        "white_patch_radius": integer(
            "WhitePatchRadius",
            2,
        ),
        "white_search_step": integer(
            "WhiteSearchStep",
            3,
        ),
        "center_hit_step": integer(
            "CenterHitStepPx",
            14,
        ),
        "center_hit_max_offset": integer(
            "CenterHitMaxOffsetPx",
            196,
        ),
        "max_block_height_percent": integer(
            "MaxMessageBlockHeightPercent",
            76,
        ),
        "max_block_width_percent": integer(
            "MaxMessageBlockWidthPercent",
            96,
        ),
        "context_probe_candidates": integer(
            "ContextProbeCandidates",
            18,
        ),
        "context_probe_delay": integer(
            "ContextProbeDelayMs",
            280,
        ) / 1000.0,
        "ayugram_window_timeout": integer(
            "AyuGramWindowTimeoutMs",
            18000,
        ) / 1000.0,
        "ayugram_relaunch_delay": integer(
            "AyuGramRelaunchDelayMs",
            1200,
        ) / 1000.0,
        "forward_anchor_top_pad": integer(
            "ForwardAnchorTopPadPx",
            16,
        ),
        "forward_anchor_bottom_pad": integer(
            "ForwardAnchorBottomPadPx",
            8,
        ),
        "forward_anchor_click_band": integer(
            "ForwardAnchorClickBandPx",
            64,
        ),
        "forward_row_y_offset": integer(
            "ForwardRowYOffsetPx",
            12,
        ),
        "forward_icon_x_offset": integer(
            "ForwardIconOffsetXPx",
            104,
        ),
        "forward_row_control_band": integer(
            "ForwardRowControlBandPx",
            34,
        ),
        "source_transition_timeout": integer(
            "SourceTransitionTimeoutMs",
            3000,
        ) / 1000.0,
        "source_transition_retry_step": integer(
            "SourceTransitionRetryStepPx",
            10,
        ),
        "source_transition_retry_count": integer(
            "SourceTransitionRetryCount",
            3,
        ),
        "forward_template_path": (
            ROOT
            / scan.get(
                "ForwardTemplatePath",
                r"Scripts\python\assets\forwarded_from_template.png",
                raw=True,
            )
        ),
        "forward_template_min_scale": integer(
            "ForwardTemplateMinScalePct",
            75,
        ) / 100.0,
        "forward_template_max_scale": integer(
            "ForwardTemplateMaxScalePct",
            135,
        ) / 100.0,
        "forward_template_scale_step": integer(
            "ForwardTemplateScaleStepPct",
            5,
        ) / 100.0,
        "forward_template_threshold": integer(
            "ForwardTemplateMatchThresholdPct",
            72,
        ) / 100.0,
        "forward_template_search_above": integer(
            "ForwardTemplateSearchAbovePx",
            42,
        ),
        "forward_template_search_below": integer(
            "ForwardTemplateSearchBelowPx",
            48,
        ),
        "forward_recenter_enabled": scan.getboolean(
            "ForwardRecenterEnabled",
            fallback=True,
        ),
        "forward_recenter_max_steps": max(
            1,
            integer(
                "ForwardRecenterMaxSteps",
                20,
            ),
        ),
        "forward_recenter_wheel_notches": max(
            1,
            integer(
                "ForwardRecenterWheelNotches",
                2,
            ),
        ),
        "forward_recenter_settle": integer(
            "ForwardRecenterSettleMs",
            260,
        ) / 1000.0,
        "forward_recenter_visible_margin": max(
            0,
            integer(
                "ForwardRecenterVisibleMarginPx",
                18,
            ),
        ),
        "forward_recenter_fingerprint_min_score": integer(
            "ForwardRecenterFingerprintMinScorePct",
            52,
        ) / 100.0,
        "forward_visual_max_anchor_delta": max(
            40,
            integer(
                "ForwardVisualMaxAnchorDeltaPx",
                180,
            ),
        ),
        "hidden_source_tooltip_path": (
            ROOT
            / scan.get(
                "HiddenSourceTooltipPath",
                r"Scripts\python\assets\hidden_account_tooltip.png",
                raw=True,
            )
        ),
        "hidden_source_threshold": integer(
            "HiddenSourceMatchThresholdPct",
            76,
        ) / 100.0,
        "hidden_source_min_scale": integer(
            "HiddenSourceMinScalePct",
            75,
        ) / 100.0,
        "hidden_source_max_scale": integer(
            "HiddenSourceMaxScalePct",
            140,
        ) / 100.0,
        "hidden_source_scale_step": integer(
            "HiddenSourceScaleStepPct",
            5,
        ) / 100.0,
        "hidden_source_radius_x": max(
            120,
            integer(
                "HiddenSourceSearchRadiusXPx",
                430,
            ),
        ),
        "hidden_source_radius_y": max(
            80,
            integer(
                "HiddenSourceSearchRadiusYPx",
                240,
            ),
        ),
        "hidden_source_fast_template_path": (
            ROOT
            / scan.get(
                "HiddenSourceFastTemplatePath",
                r"Scripts\python\assets\hidden_account_tooltip_v29.png",
                raw=True,
            )
        ),
        "hidden_source_fast_threshold": integer(
            "HiddenSourceFastMatchThresholdPct",
            72,
        ) / 100.0,
        "hidden_source_fast_min_scale": integer(
            "HiddenSourceFastMinScalePct",
            80,
        ) / 100.0,
        "hidden_source_fast_max_scale": integer(
            "HiddenSourceFastMaxScalePct",
            130,
        ) / 100.0,
        "hidden_source_fast_scale_step": integer(
            "HiddenSourceFastScaleStepPct",
            10,
        ) / 100.0,
        "hidden_source_fast_visual_every": max(
            1,
            integer(
                "HiddenSourceFastVisualEveryN",
                2,
            ),
        ),
        "source_toast_visual_watch": max(
            0.20,
            integer(
                "SourceToastVisualWatchMs",
                1800,
            ) / 1000.0,
        ),
        "source_toast_visual_poll": max(
            0.03,
            integer(
                "SourceToastVisualPollMs",
                80,
            ) / 1000.0,
        ),
        "source_toast_visual_margin_x_pct": max(
            0,
            min(
                30,
                integer(
                    "SourceToastVisualSearchMarginXPct",
                    8,
                ),
            ),
        ),
        "source_toast_visual_margin_y_pct": max(
            0,
            min(
                30,
                integer(
                    "SourceToastVisualSearchMarginYPct",
                    5,
                ),
            ),
        ),
        # V31: short "Message doesn't exist." toast shown by AyuGram
        # when tg://privatepost points past the end of the target chat.
        # This is watched immediately after navigation, before heavy UIA work.
        "missing_toast_template_path": (
            ROOT
            / scan.get(
                "MissingToastTemplatePath",
                r"Scripts\python\assets\message_doesnt_exist_toast.png",
                raw=True,
            )
        ),
        "missing_toast_threshold": integer(
            "MissingToastMatchThresholdPct",
            82,
        ) / 100.0,
        "missing_toast_min_scale": integer(
            "MissingToastMinScalePct",
            80,
        ) / 100.0,
        "missing_toast_max_scale": integer(
            "MissingToastMaxScalePct",
            130,
        ) / 100.0,
        "missing_toast_scale_step": integer(
            "MissingToastScaleStepPct",
            10,
        ) / 100.0,
        "missing_toast_visual_poll": max(
            0.03,
            integer(
                "MissingToastVisualPollMs",
                55,
            ) / 1000.0,
        ),
        "missing_toast_clear_timeout": max(
            0.40,
            integer(
                "MissingToastClearTimeoutMs",
                1600,
            ) / 1000.0,
        ),
        "no_chat_selected_template_path": (
            ROOT
            / scan.get(
                "NoChatSelectedTemplatePath",
                r"Scripts\python\assets\no_chat_selected_template.png",
                raw=True,
            )
        ),
        "no_chat_selected_threshold": integer(
            "NoChatSelectedMatchThresholdPct",
            76,
        ) / 100.0,
        "no_chat_selected_min_scale": integer(
            "NoChatSelectedMinScalePct",
            70,
        ) / 100.0,
        "no_chat_selected_max_scale": integer(
            "NoChatSelectedMaxScalePct",
            145,
        ) / 100.0,
        "no_chat_selected_scale_step": integer(
            "NoChatSelectedScaleStepPct",
            5,
        ) / 100.0,
        "no_chat_selected_radius_x_pct": max(
            10,
            min(
                50,
                integer(
                    "NoChatSelectedSearchRadiusXPct",
                    42,
                ),
            ),
        ),
        "no_chat_selected_radius_y_pct": max(
            10,
            min(
                50,
                integer(
                    "NoChatSelectedSearchRadiusYPct",
                    36,
                ),
            ),
        ),
        "no_chat_check_during_probe_every": max(
            1,
            integer(
                "NoChatCheckDuringProbeEveryN",
                4,
            ),
        ),
        "source_inaccessible_template_path": (
            ROOT
            / scan.get(
                "SourceInaccessibleTemplatePath",
                r"Scripts\python\assets\source_inaccessible_template.png",
                raw=True,
            )
        ),
        "source_inaccessible_threshold": integer(
            "SourceInaccessibleMatchThresholdPct",
            74,
        ) / 100.0,
        "source_inaccessible_min_scale": integer(
            "SourceInaccessibleMinScalePct",
            70,
        ) / 100.0,
        "source_inaccessible_max_scale": integer(
            "SourceInaccessibleMaxScalePct",
            150,
        ) / 100.0,
        "source_inaccessible_scale_step": integer(
            "SourceInaccessibleScaleStepPct",
            5,
        ) / 100.0,
        "source_inaccessible_visual_every": max(
            1,
            integer(
                "SourceInaccessibleVisualEveryN",
                3,
            ),
        ),
        "forward_icon_after_text": integer(
            "ForwardIconAfterTextPx",
            10,
        ),
        "forward_icon_visual_retry_step": integer(
            "ForwardIconVisualRetryStepPx",
            4,
        ),
        "forward_icon_visual_retry_count": integer(
            "ForwardIconVisualRetryCount",
            3,
        ),
        "source_probe_x_percentages": [
            int(part.strip())
            for part in scan.get(
                "SourceProbeXPercentages",
                "18,28,38,48,58,68",
                raw=True,
            ).split(",")
            if part.strip()
        ],
        "source_probe_y_offsets": [
            int(part.strip())
            for part in scan.get(
                "SourceProbeYOffsetsPx",
                "0,-70,70,-140,140,-210,210",
                raw=True,
            ).split(",")
            if part.strip()
        ],
        "source_probe_menu_delay": integer(
            "SourceProbeMenuDelayMs",
            300,
        ) / 1000.0,
        "source_probe_max_attempts": integer(
            "SourceProbeMaxAttempts",
            42,
        ),
        "source_probe_patch_radius": integer(
            "SourceProbePatchRadiusPx",
            14,
        ),
        "source_probe_uia_text_first": scan.getboolean(
            "SourceProbeUIATextFirst",
            fallback=True,
        ),
        "source_probe_uia_min_text_chars": max(
            8,
            integer(
                "SourceProbeUIAMinTextChars",
                18,
            ),
        ),
        "source_probe_uia_max_controls": max(
            1,
            integer(
                "SourceProbeUIAMaxControls",
                18,
            ),
        ),
        "source_probe_uia_max_points": max(
            8,
            integer(
                "SourceProbeUIAMaxPoints",
                80,
            ),
        ),
        "source_probe_uia_bottom_offsets": [
            int(part.strip())
            for part in scan.get(
                "SourceProbeUIABottomOffsetsPx",
                "120,160,200,80,240,280,320",
                raw=True,
            ).split(",")
            if part.strip()
        ],
        "source_probe_uia_x_percentages": [
            int(part.strip())
            for part in scan.get(
                "SourceProbeUIAXPercentages",
                "14,26,38,50",
                raw=True,
            ).split(",")
            if part.strip()
        ],
        "source_probe_prefer_flat": (
            scan.get(
                "SourceProbePreferFlatArea",
                "yes",
                raw=True,
            ).strip().lower()
            in {"1", "yes", "true", "on"}
        ),
        "context_menu_action_offsets_x": [
            int(part.strip())
            for part in scan.get(
                "ContextMenuActionOffsetsXPx",
                "0,42,72,96",
                raw=True,
            ).split(",")
            if part.strip()
        ],
        "copy_text_icon_path": (
            ROOT
            / scan.get(
                "CopyTextIconPath",
                r"Scripts\python\assets\copy_text_icon.png",
                raw=True,
            )
        ),
        "copy_post_link_icon_path": (
            ROOT
            / scan.get(
                "CopyPostLinkIconPath",
                r"Scripts\python\assets\copy_post_link_icon.png",
                raw=True,
            )
        ),
        "context_icon_min_scale": integer(
            "ContextIconMinScalePct",
            75,
        ) / 100.0,
        "context_icon_max_scale": integer(
            "ContextIconMaxScalePct",
            140,
        ) / 100.0,
        "context_icon_scale_step": integer(
            "ContextIconScaleStepPct",
            5,
        ) / 100.0,
        "context_icon_threshold": integer(
            "ContextIconMatchThresholdPct",
            78,
        ) / 100.0,
        "context_menu_search_radius_x": integer(
            "ContextMenuSearchRadiusXPx",
            380,
        ),
        "context_menu_search_radius_y": integer(
            "ContextMenuSearchRadiusYPx",
            360,
        ),
        "context_icon_pair_max_x_delta": integer(
            "ContextIconPairMaxXDeltaPx",
            36,
        ),
        "context_icon_pair_min_y_delta": integer(
            "ContextIconPairMinYDeltaPx",
            18,
        ),
        "context_icon_pair_max_y_delta": integer(
            "ContextIconPairMaxYDeltaPx",
            100,
        ),
        "context_clipboard_wait": integer(
            "ContextClipboardWaitMs",
            650,
        ) / 1000.0,
        "ayugram_path": Path(
            ayugram_path
        ),
        "edge_path": edge_path,
        "messages_csv": (
            ROOT
            / output.get(
                "MessagesCsv",
                r"Output\messages.csv",
                raw=True,
            )
        ),
    }


def load_state(
    settings: dict[str, Any],
) -> dict[str, Any]:
    if not STATE_PATH.exists():
        return {
            "resume_index": settings[
                "start_index"
            ],
            "first_missing_index": None,
            "last_checked_index": None,
            "updated_at": now_iso(),
        }

    try:
        state = json.loads(
            STATE_PATH.read_text(
                encoding="utf-8"
            )
        )
    except Exception:
        state = {}

    state.setdefault(
        "resume_index",
        settings["start_index"],
    )
    state.setdefault(
        "first_missing_index",
        None,
    )
    state.setdefault(
        "last_checked_index",
        None,
    )

    return state


def save_state(state: dict[str, Any]) -> None:
    state["updated_at"] = now_iso()
    write_json(
        STATE_PATH,
        state,
    )


def find_edge_path(
    configured: Path | None,
) -> Path:
    candidates: list[Path] = []

    if configured:
        candidates.append(configured)

    for variable in (
        "PROGRAMFILES(X86)",
        "PROGRAMFILES",
        "LOCALAPPDATA",
    ):
        base = os.environ.get(
            variable,
            "",
        )

        if not base:
            continue

        candidates.extend(
            [
                Path(base)
                / "Microsoft"
                / "Edge"
                / "Application"
                / "msedge.exe",
                Path(base)
                / "Programs"
                / "Microsoft Edge"
                / "Application"
                / "msedge.exe",
            ]
        )

    for path in candidates:
        if path.exists():
            return path

    raise RuntimeError(
        "Microsoft Edge не найден. "
        "Укажи EdgePath в config.ini."
    )


def ensure_edge_window(
    edge_path: Path,
):
    desktop = Desktop(
        backend="uia"
    )

    for window in desktop.windows():
        try:
            pid = window.element_info.process_id
            process = psutil.Process(pid)

            if (
                process.name().lower()
                == "msedge.exe"
                and window.is_visible()
            ):
                return window
        except Exception:
            pass

    subprocess.Popen(
        [
            str(edge_path),
            "--new-window",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    deadline = time.time() + 10

    while time.time() < deadline:
        for window in Desktop(
            backend="uia"
        ).windows():
            try:
                process = psutil.Process(
                    window.element_info.process_id
                )

                if (
                    process.name().lower()
                    == "msedge.exe"
                    and window.is_visible()
                ):
                    return window
            except Exception:
                pass

        time.sleep(0.3)

    raise RuntimeError(
        "Не удалось открыть Edge."
    )


def navigate_edge(
    edge_window,
    url: str,
    delay: float,
) -> None:
    edge_window.set_focus()

    pyperclip.copy(url)

    send_keys("^l")
    time.sleep(0.08)
    send_keys("^v")
    send_keys("{ENTER}")

    time.sleep(delay)


def ayugram_process_ids() -> list[int]:
    result = []

    for process in psutil.process_iter(
        ["pid", "name", "exe"]
    ):
        try:
            name = (
                process.info.get("name")
                or ""
            ).lower()

            exe = (
                process.info.get("exe")
                or ""
            )

            exe_name = (
                Path(exe).name.lower()
                if exe
                else ""
            )

            if (
                name == "ayugram.exe"
                or exe_name == "ayugram.exe"
            ):
                result.append(
                    int(
                        process.info["pid"]
                    )
                )
        except Exception:
            continue

    return sorted(
        set(result)
    )


def process_is_ayugram(pid: int) -> bool:
    try:
        process = psutil.Process(pid)

        name = (
            process.name()
            or ""
        ).lower()

        try:
            exe_name = (
                Path(
                    process.exe()
                ).name.lower()
            )
        except Exception:
            exe_name = ""

        return (
            name == "ayugram.exe"
            or exe_name == "ayugram.exe"
        )

    except Exception:
        return False


def visible_ayugram_uia_window():
    """
    First choice: enumerate all visible UIA top-level windows and verify
    their real process executable is AyuGram.exe.
    """
    desktop = Desktop(
        backend="uia"
    )

    candidates = []

    try:
        windows = desktop.windows()
    except Exception:
        windows = []

    for window in windows:
        try:
            if not window.is_visible():
                continue

            pid = int(
                window.element_info.process_id
            )

            if not process_is_ayugram(
                pid
            ):
                continue

            rect = window.rectangle()

            area = max(
                0,
                rect.width()
            ) * max(
                0,
                rect.height()
            )

            if area <= 0:
                continue

            candidates.append(
                (
                    area,
                    window,
                    pid,
                    int(
                        window.handle
                    ),
                )
            )

        except Exception:
            continue

    if not candidates:
        return None

    candidates.sort(
        key=lambda row: row[0],
        reverse=True,
    )

    area, window, pid, hwnd = (
        candidates[0]
    )

    log(
        "AYUGRAM WINDOW UIA "
        f"pid={pid} hwnd={hwnd} "
        f"area={area}"
    )

    return window


def visible_ayugram_win32_handle() -> int | None:
    """
    Fallback: Qt windows may be easier to enumerate with Win32.
    Find the real AyuGram HWND there, then wrap the same HWND using UIA.
    """
    desktop = Desktop(
        backend="win32"
    )

    candidates = []

    try:
        windows = desktop.windows()
    except Exception:
        windows = []

    for window in windows:
        try:
            if not window.is_visible():
                continue

            try:
                pid = int(
                    window.process_id()
                )
            except Exception:
                try:
                    pid = int(
                        window.element_info.process_id
                    )
                except Exception:
                    continue

            if not process_is_ayugram(
                pid
            ):
                continue

            rect = window.rectangle()

            area = max(
                0,
                rect.width()
            ) * max(
                0,
                rect.height()
            )

            if area <= 0:
                continue

            candidates.append(
                (
                    area,
                    int(
                        window.handle
                    ),
                    pid,
                )
            )

        except Exception:
            continue

    if not candidates:
        return None

    candidates.sort(
        key=lambda row: row[0],
        reverse=True,
    )

    area, hwnd, pid = (
        candidates[0]
    )

    log(
        "AYUGRAM WINDOW WIN32 "
        f"pid={pid} hwnd={hwnd} "
        f"area={area}"
    )

    return hwnd


def wrap_ayugram_hwnd_uia(
    hwnd: int,
):
    try:
        window = (
            Desktop(
                backend="uia"
            )
            .window(
                handle=hwnd
            )
            .wrapper_object()
        )

        if window.is_visible():
            log(
                "AYUGRAM HWND wrapped by UIA "
                f"hwnd={hwnd}"
            )
            return window

    except Exception as exception:
        log(
            "AYUGRAM HWND UIA wrap failed "
            f"hwnd={hwnd} "
            f"error={exception!r}"
        )

    return None


def prepare_ayugram_window(
    window,
):
    try:
        window.restore()
    except Exception:
        pass

    try:
        window.maximize()
    except Exception:
        pass

    try:
        window.set_focus()
    except Exception:
        pass

    time.sleep(0.35)

    return window


def ensure_ayugram(
    settings: dict[str, Any],
):
    path = settings[
        "ayugram_path"
    ]

    timeout = max(
        5.0,
        settings[
            "ayugram_window_timeout"
        ],
    )

    relaunch_delay = max(
        0.3,
        settings[
            "ayugram_relaunch_delay"
        ],
    )

    existing_pids = (
        ayugram_process_ids()
    )

    log(
        "AYUGRAM CONNECT start "
        f"existing_pids={existing_pids}"
    )

    # If a visible window already exists, use it immediately.
    window = (
        visible_ayugram_uia_window()
    )

    if window is not None:
        return prepare_ayugram_window(
            window
        )

    hwnd = (
        visible_ayugram_win32_handle()
    )

    if hwnd is not None:
        window = (
            wrap_ayugram_hwnd_uia(
                hwnd
            )
        )

        if window is not None:
            return prepare_ayugram_window(
                window
            )

    if not path.is_file():
        raise RuntimeError(
            "AyuGram.exe not found. Start AyuGram first or set "
            "[Scan] AyuGramPath in config.ini: " + str(path)
        )

    # Important V12 behavior:
    # even if AyuGram.exe is already running, launch AyuGram.exe again.
    # Single-instance Telegram/AyuGram should signal the existing process
    # and bring its hidden/tray/minimized main window to the foreground.
    log(
        "AYUGRAM CONNECT no visible window; "
        "launching executable to restore/show existing instance."
    )

    try:
        subprocess.Popen(
            [str(path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exception:
        raise RuntimeError(
            "Не удалось запустить AyuGram.exe: "
            + repr(exception)
        ) from exception

    time.sleep(
        relaunch_delay
    )

    deadline = (
        time.time()
        + timeout
    )

    last_pid_log = None

    while time.time() < deadline:
        pids = (
            ayugram_process_ids()
        )

        pid_snapshot = tuple(
            pids
        )

        if pid_snapshot != last_pid_log:
            log(
                "AYUGRAM CONNECT waiting "
                f"pids={pids}"
            )
            last_pid_log = (
                pid_snapshot
            )

        window = (
            visible_ayugram_uia_window()
        )

        if window is not None:
            return (
                prepare_ayugram_window(
                    window
                )
            )

        hwnd = (
            visible_ayugram_win32_handle()
        )

        if hwnd is not None:
            window = (
                wrap_ayugram_hwnd_uia(
                    hwnd
                )
            )

            if window is not None:
                return (
                    prepare_ayugram_window(
                        window
                    )
                )

        time.sleep(0.35)

    raise RuntimeError(
        "AyuGram.exe запущен, но главное окно не удалось найти "
        "ни через UI Automation, ни через Win32. "
        "Попробуй вручную открыть главное окно AyuGram из трея "
        "и повторить запуск."
    )

def open_message_in_ayugram(
    settings: dict[str, Any],
    index: int,
) -> None:
    uri = (
        "tg://privatepost"
        "?channel="
        + settings["chat_id"]
        + "&post="
        + str(index)
    )

    os.startfile(uri)


def _v56_check_uia_read_budget(
    *,
    stage: str,
    started: float,
    budget_seconds: float,
    phase: str,
    seen: int,
) -> None:
    """Check after each UIA operation; never return incomplete UIA snapshots."""
    check_index_timeout()
    elapsed = time.perf_counter() - started
    remaining = (
        _CURRENT_INDEX_DEADLINE - time.perf_counter()
        if _CURRENT_INDEX_DEADLINE is not None
        else None
    )
    if elapsed >= budget_seconds or (
        remaining is not None
        and remaining < SOURCE_UIA_REMAINING_RESERVE_SECONDS_V56
    ):
        log(
            'SOURCE UIA BUDGET V56 '
            f'index={_current_index_text()} stage={stage!r} '
            f'phase={phase} seen={seen} elapsed={elapsed:.3f}s '
            f'budget={budget_seconds:.3f}s '
            f'index_remaining={remaining if remaining is not None else "none"} '
            'action=recoverable_uncertain'
        )
        raise SourceUiaReadBudgetError('source_uia_read_budget')


def control_items(
    window,
    *,
    stage: str = '',
    budget_seconds: float | None = None,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    bounded = budget_seconds is not None
    started = time.perf_counter()

    if bounded:
        _v56_check_uia_read_budget(
            stage=stage, started=started,
            budget_seconds=float(budget_seconds), phase='before_descendants', seen=0,
        )
        log('SOURCE UIA READ V56 start stage=' + repr(stage)
            + ' index=' + _current_index_text())

    check_index_timeout()
    try:
        controls = window.descendants()
    except RecoverableScannerUncertainError:
        raise
    except Exception as exc:
        if bounded:
            log('SOURCE UIA READ V56 descendants_error stage=' + repr(stage)
                + ' error=' + repr(exc))
            raise SourceUiaReadBudgetError('source_uia_read_failed') from exc
        controls = []
    check_index_timeout()
    if bounded:
        _v56_check_uia_read_budget(
            stage=stage, started=started,
            budget_seconds=float(budget_seconds), phase='after_descendants',
            seen=len(controls),
        )

    for control in controls:
        check_index_timeout()
        if bounded:
            _v56_check_uia_read_budget(
                stage=stage, started=started,
                budget_seconds=float(budget_seconds), phase='before_control',
                seen=len(result),
            )
        try:
            rect = rect_of(control)

            if rect is None:
                continue

            item_text = normalized_text(control.window_text())

            result.append(
                {
                    'control': control,
                    'text': item_text,
                    'rect': rect,
                    'type': (control.element_info.control_type or ''),
                }
            )
        except RecoverableScannerUncertainError:
            raise
        except Exception:
            continue
        finally:
            # A synchronous UIA/COM call may return after the soft budget.
            # Raise here before returning partial data (and before further UIA).
            if bounded:
                _v56_check_uia_read_budget(
                    stage=stage, started=started,
                    budget_seconds=float(budget_seconds), phase='after_control',
                    seen=len(result),
                )

    if bounded:
        _v56_check_uia_read_budget(
            stage=stage, started=started,
            budget_seconds=float(budget_seconds), phase='complete',
            seen=len(result),
        )
        log(
            'SOURCE UIA READ V56 complete stage=' + repr(stage)
            + ' index=' + _current_index_text()
            + ' controls=' + str(len(result))
            + ' elapsed=' + f'{time.perf_counter() - started:.3f}s'
        )

    return result


def detect_chat_area(
    window,
    settings: dict[str, Any],
    items: list[dict[str, Any]],
) -> Rect:
    window_rect = rect_of(window)

    if window_rect is None:
        raise RuntimeError(
            "Не удалось определить размер окна AyuGram."
        )

    width = window_rect.width
    height = window_rect.height

    chat_left = int(
        window_rect.left
        + width
        * settings["chat_left_percent"]
        / 100
    )
    chat_right = int(
        window_rect.left
        + width
        * settings["chat_right_percent"]
        / 100
    )
    chat_top = int(
        window_rect.top
        + height
        * settings["chat_top_percent"]
        / 100
    )
    chat_bottom = int(
        window_rect.top
        + height
        * settings["chat_bottom_percent"]
        / 100
    )

    # Bottom: prefer input/composer controls.
    input_candidates = []

    for item in items:
        text = item["text"].lower()

        if (
            "write a message" in text
            or "message..." in text
            or "сообщение" == text
            or "написать сообщение" in text
        ):
            if item["rect"].top > (
                window_rect.top
                + height * 0.65
            ):
                input_candidates.append(
                    item["rect"]
                )

    if input_candidates:
        chat_bottom = min(
            rect.top
            for rect in input_candidates
        ) - 6

    # Right panel: detect a tall Pane/Group anchored at the right edge.
    right_panels = []

    for item in items:
        rect = item["rect"]
        control_type = item["type"].lower()

        if control_type not in {
            "pane",
            "group",
            "custom",
        }:
            continue

        if (
            rect.right >= window_rect.right - 12
            and rect.left
            > window_rect.left
            + width * 0.60
            and rect.width >= 210
            and rect.height
            >= height * 0.55
            and rect.width
            <= width * 0.35
        ):
            right_panels.append(rect)

    if right_panels:
        candidate = min(
            right_panels,
            key=lambda rect: rect.left,
        )

        if candidate.left > (
            chat_left + 180
        ):
            chat_right = (
                candidate.left - 8
            )

    area = Rect(
        chat_left,
        chat_top,
        chat_right,
        chat_bottom,
    )

    log(
        "CHAT AREA "
        f"{area.left},{area.top},"
        f"{area.right},{area.bottom} "
        f"targetY={area.cy}"
    )

    return area


def mostly_inside(
    child: Rect,
    parent: Rect,
) -> bool:
    clipped = child.clipped(parent)

    if child.width <= 0 or child.height <= 0:
        return False

    intersection = (
        clipped.width * clipped.height
    )
    own = child.width * child.height

    return (
        intersection
        / max(1, own)
        >= 0.70
    )


def ancestor_candidates(
    control,
    chat_area: Rect,
) -> list[
    tuple[Any, Rect, str]
]:
    candidates = []

    current = control

    for _ in range(8):
        try:
            current = current.parent()
        except Exception:
            break

        if current is None:
            break

        rect = rect_of(current)

        if rect is None:
            continue

        if not mostly_inside(
            rect,
            chat_area,
        ):
            continue

        if (
            rect.width < 150
            or rect.height < 32
            or rect.width
            > chat_area.width * 0.98
            or rect.height
            > chat_area.height * 0.88
        ):
            continue

        try:
            kind = (
                current.element_info.control_type
                or ""
            )
        except Exception:
            kind = ""

        candidates.append(
            (
                current,
                rect,
                kind,
            )
        )

    return candidates


def dedupe_blocks(
    blocks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    result = []

    for block in sorted(
        blocks,
        key=lambda item: (
            item["rect"].height,
            item["rect"].width,
        ),
    ):
        rect = block["rect"]

        duplicate = False

        for existing in result:
            other = existing["rect"]

            if (
                abs(rect.left - other.left)
                <= 7
                and abs(rect.top - other.top)
                <= 7
                and abs(
                    rect.right - other.right
                )
                <= 7
                and abs(
                    rect.bottom
                    - other.bottom
                )
                <= 7
            ):
                duplicate = True
                break

        if not duplicate:
            result.append(block)

    return result


def discover_message_blocks(
    window,
    chat_area: Rect,
    items: list[dict[str, Any]],
    settings: dict[str, Any],
) -> list[dict[str, Any]]:
    """
    Fallback discovery from the UIA tree.

    V10 accepted giant ancestors representing almost the whole message pane.
    V11 rejects containers that are too large relative to chat_area.
    """
    blocks = []

    max_height = (
        chat_area.height
        * settings[
            "max_block_height_percent"
        ]
        / 100
    )

    max_width = (
        chat_area.width
        * settings[
            "max_block_width_percent"
        ]
        / 100
    )

    relevant_items = [
        item
        for item in items
        if item["rect"].intersects(
            chat_area
        )
        and chat_area.left
        <= item["rect"].cx
        <= chat_area.right
    ]

    for item in relevant_items:
        for control, rect, kind in (
            ancestor_candidates(
                item["control"],
                chat_area,
            )
        ):
            if rect.height > max_height:
                continue

            if rect.width > max_width:
                continue

            if (
                rect.left
                < chat_area.left - 16
                or rect.right
                > chat_area.right + 16
            ):
                continue

            contained = [
                child
                for child in relevant_items
                if rect.contains_point(
                    child["rect"].cx,
                    child["rect"].cy,
                )
            ]

            text_count = sum(
                1
                for child in contained
                if child["text"]
            )

            forwarded_count = sum(
                1
                for child in contained
                if contains_forwarded(
                    child["text"]
                )
            )

            kind_low = kind.lower()

            type_bonus = (
                0
                if kind_low
                in {
                    "custom",
                    "group",
                    "listitem",
                }
                else 22
            )

            if (
                text_count == 0
                and forwarded_count == 0
            ):
                continue

            blocks.append(
                {
                    "control": control,
                    "rect": rect,
                    "kind": kind,
                    "items": contained,
                    "text_count": text_count,
                    "forwarded_count": (
                        forwarded_count
                    ),
                    "type_bonus": type_bonus,
                    "origin": "tree",
                }
            )

    return dedupe_blocks(
        blocks
    )

def controls_inside_rect(
    items: list[dict[str, Any]],
    rect: Rect,
) -> list[dict[str, Any]]:
    return [
        item
        for item in items
        if rect.contains_point(
            item["rect"].cx,
            item["rect"].cy,
        )
    ]


def plausible_block_rect(
    rect: Rect,
    chat_area: Rect,
    settings: dict[str, Any],
) -> bool:
    if rect.width < 140:
        return False

    if rect.height < 28:
        return False

    if rect.height > (
        chat_area.height
        * settings[
            "max_block_height_percent"
        ]
        / 100
    ):
        return False

    if rect.width > (
        chat_area.width
        * settings[
            "max_block_width_percent"
        ]
        / 100
    ):
        return False

    if (
        rect.left < chat_area.left - 18
        or rect.right > chat_area.right + 18
    ):
        return False

    if not rect.intersects(
        chat_area
    ):
        return False

    return True


def block_from_hit_control(
    hit_control,
    chat_area: Rect,
    items: list[dict[str, Any]],
    settings: dict[str, Any],
) -> dict[str, Any] | None:
    """
    Ascend from the exact UIA element under a center probe point.

    Pick the smallest plausible ancestor that behaves like a single
    Telegram message rather than the whole scrolling pane.
    """
    current = hit_control
    candidates = []

    for depth in range(10):
        if current is None:
            break

        rect = rect_of(
            current
        )

        if (
            rect is not None
            and plausible_block_rect(
                rect,
                chat_area,
                settings,
            )
        ):
            contained = (
                controls_inside_rect(
                    items,
                    rect,
                )
            )

            text_count = sum(
                1
                for item in contained
                if item["text"]
            )

            forwarded_count = sum(
                1
                for item in contained
                if contains_forwarded(
                    item["text"]
                )
            )

            try:
                kind = (
                    current
                    .element_info
                    .control_type
                    or ""
                )
            except Exception:
                kind = ""

            kind_low = (
                kind.lower()
            )

            # Reject likely tiny leaf wrappers unless they have several
            # meaningful descendants.
            if (
                rect.height >= 38
                and (
                    text_count >= 1
                    or forwarded_count >= 1
                )
            ):
                type_bonus = (
                    0
                    if kind_low in {
                        "custom",
                        "group",
                        "listitem",
                    }
                    else 18
                )

                candidates.append(
                    {
                        "control": current,
                        "rect": rect,
                        "kind": kind,
                        "items": contained,
                        "text_count": text_count,
                        "forwarded_count": (
                            forwarded_count
                        ),
                        "type_bonus": (
                            type_bonus
                        ),
                        "origin": (
                            "hit-test"
                        ),
                        "ancestor_depth": depth,
                    }
                )

        try:
            current = (
                current.parent()
            )
        except Exception:
            break

    if not candidates:
        return None

    # Prefer the smallest useful ancestor. Forwarded content strongly
    # suggests we reached the actual message card.
    candidates.sort(
        key=lambda block: (
            0
            if block[
                "forwarded_count"
            ] > 0
            else 1,
            block["rect"].height,
            block["rect"].width,
            block[
                "ancestor_depth"
            ],
        )
    )

    return candidates[0]


def hit_test_message_blocks(
    chat_area: Rect,
    items: list[dict[str, Any]],
    settings: dict[str, Any],
) -> list[dict[str, Any]]:
    """
    Probe actual UIA elements around the vertical center of the message area.

    If targetY falls between two messages, scan upward/downward in small
    steps. Probe several X positions because Telegram bubbles need not
    cover the geometric horizontal center.
    """
    desktop = Desktop(
        backend="uia"
    )

    step = max(
        6,
        settings[
            "center_hit_step"
        ],
    )

    maximum = max(
        step,
        settings[
            "center_hit_max_offset"
        ],
    )

    offsets = [0]

    distance = step

    while distance <= maximum:
        offsets.extend(
            [
                -distance,
                distance,
            ]
        )
        distance += step

    x_positions = [
        int(
            chat_area.left
            + chat_area.width * ratio
        )
        for ratio in (
            0.52,
            0.64,
            0.74,
            0.42,
        )
    ]

    found = []

    for offset in offsets:
        y = (
            chat_area.cy
            + offset
        )

        if (
            y < chat_area.top
            or y > chat_area.bottom
        ):
            continue

        for x in x_positions:
            try:
                hit = desktop.from_point(
                    x,
                    y,
                )
            except Exception:
                continue

            try:
                hit_text = (
                    normalized_text(
                        hit.window_text()
                    )
                )
                hit_type = (
                    hit.element_info
                    .control_type
                    or ""
                )
            except Exception:
                hit_text = ""
                hit_type = ""

            block = (
                block_from_hit_control(
                    hit,
                    chat_area,
                    items,
                    settings,
                )
            )

            if block is None:
                continue

            block = dict(block)
            block[
                "probe_offset"
            ] = offset
            block[
                "probe_point"
            ] = (
                x,
                y,
            )

            log(
                "CENTER HIT "
                f"point={x},{y} "
                f"offset={offset} "
                f"hit_type={hit_type!r} "
                f"hit_text={hit_text[:80]!r} "
                "block="
                f"{block['rect'].left},"
                f"{block['rect'].top},"
                f"{block['rect'].right},"
                f"{block['rect'].bottom}"
            )

            found.append(
                block
            )

            # A block actually containing targetY is already a strong hit.
            if block[
                "rect"
            ].contains_y(
                chat_area.cy
            ):
                return dedupe_blocks(
                    found
                )

    return dedupe_blocks(
        found
    )


def forwarded_parent_blocks(
    chat_area: Rect,
    items: list[dict[str, Any]],
    settings: dict[str, Any],
) -> list[dict[str, Any]]:
    """
    User-requested fallback: derive each Forwarded from parent message,
    then choose the parent whose center is closest to chat center.
    """
    result = []

    for item in items:
        if not contains_forwarded(
            item["text"]
        ):
            continue

        if not item[
            "rect"
        ].intersects(
            chat_area
        ):
            continue

        block = (
            block_from_hit_control(
                item["control"],
                chat_area,
                items,
                settings,
            )
        )

        if block is None:
            continue

        block = dict(block)
        block[
            "origin"
        ] = "forwarded-parent"

        result.append(
            block
        )

    return dedupe_blocks(
        result
    )


def block_distance(
    block: dict[str, Any],
    target_y: int,
) -> float:
    rect = block["rect"]

    if rect.contains_y(target_y):
        vertical = 0
    else:
        vertical = min(
            abs(target_y - rect.top),
            abs(target_y - rect.bottom),
        )

    # Prefer the smallest plausible container around the center,
    # but not tiny controls.
    height_penalty = (
        rect.height * 0.04
    )

    item_bonus = min(
        20,
        block.get(
            "text_count",
            0,
        )
        * 2
    )

    type_penalty = block.get(
        "type_bonus",
        0,
    )

    return (
        vertical * 12
        + height_penalty
        + type_penalty
        - item_bonus
    )


def choose_target_block(
    blocks: list[dict[str, Any]],
    chat_area: Rect,
) -> tuple[
    dict[str, Any],
    list[dict[str, Any]],
]:
    if not blocks:
        raise RuntimeError(
            "Не удалось определить блок сообщения около центра chat area."
        )

    ordered = sorted(
        blocks,
        key=lambda block: (
            0
            if block[
                "rect"
            ].contains_y(
                chat_area.cy
            )
            else 1,
            abs(
                block["rect"].cy
                - chat_area.cy
            ),
            block["rect"].height,
            block["rect"].width,
        ),
    )

    target = ordered[0]

    # Neighbours must represent distinct cards, not nested ancestors.
    distinct = [
        block
        for block in blocks
        if block is not target
        and (
            abs(
                block["rect"].cy
                - target["rect"].cy
            )
            > max(
                18,
                min(
                    block["rect"].height,
                    target["rect"].height,
                )
                * 0.20,
            )
        )
    ]

    above = [
        block
        for block in distinct
        if block[
            "rect"
        ].cy < target[
            "rect"
        ].cy
    ]

    below = [
        block
        for block in distinct
        if block[
            "rect"
        ].cy > target[
            "rect"
        ].cy
    ]

    neighbours = []

    if above:
        neighbours.append(
            max(
                above,
                key=lambda block: (
                    block["rect"].cy
                ),
            )
        )

    if below:
        neighbours.append(
            min(
                below,
                key=lambda block: (
                    block["rect"].cy
                ),
            )
        )

    log(
        "TARGET BLOCK V11 "
        f"origin={target.get('origin')!r} "
        f"{target['rect'].left},"
        f"{target['rect'].top},"
        f"{target['rect'].right},"
        f"{target['rect'].bottom} "
        f"centerY={target['rect'].cy} "
        f"targetY={chat_area.cy} "
        f"forwarded_count="
        f"{target.get('forwarded_count', 0)}"
    )

    return (
        target,
        neighbours,
    )

def contains_forwarded(
    text: str,
) -> bool:
    low = normalized_text(
        text
    ).lower()

    return any(
        pattern in low
        for pattern in FORWARDED_PATTERNS
    )


def source_name_from_forwarded(
    text: str,
) -> str:
    value = normalized_text(text)

    for pattern in (
        r"(?i)\bforwarded from\s+(.+)",
        r"(?i)\bforwarded message from\s+(.+)",
        r"(?i)\bпереслано от\s+(.+)",
        r"(?i)\bпереслано из\s+(.+)",
        r"(?i)\bпересланное сообщение от\s+(.+)",
    ):
        match = re.search(
            pattern,
            value,
        )

        if not match:
            continue

        name = match.group(1).strip()

        # If UIA returned the whole card as one giant string,
        # trim common following Telegram metadata.
        name = re.split(
            r"(?i)\s+(?:photo|video|file|gif|sticker|received at|views?|участников:|призовых мест:|дата розыгрыша:)",
            name,
            maxsplit=1,
        )[0].strip()

        return name

    return ""


def forwarded_items_in_block(
    block: dict[str, Any],
) -> list[dict[str, Any]]:
    return [
        item
        for item in block["items"]
        if contains_forwarded(
            item["text"]
        )
    ]


def find_source_link_control_near_forwarded(
    forwarded_item: dict[str, Any],
    block: dict[str, Any],
) -> dict[str, Any] | None:
    f_rect = forwarded_item["rect"]

    candidates = []

    for item in block["items"]:
        if item is forwarded_item:
            continue

        rect = item["rect"]
        text = item["text"]

        if not text:
            continue

        # Same visual row and to the right of "Forwarded from".
        vertical_overlap = min(
            f_rect.bottom,
            rect.bottom,
        ) - max(
            f_rect.top,
            rect.top,
        )

        if vertical_overlap <= 0:
            continue

        if (
            rect.left
            >= f_rect.left
            and rect.left
            <= f_rect.right + 180
        ):
            kind = item["type"].lower()

            score = (
                abs(rect.cy - f_rect.cy)
                + max(
                    0,
                    rect.left
                    - f_rect.right
                )
            )

            if kind in {
                "hyperlink",
                "button",
            }:
                score -= 30

            candidates.append(
                (
                    score,
                    item,
                )
            )

    if not candidates:
        return None

    candidates.sort(
        key=lambda pair: pair[0]
    )

    return candidates[0][1]


def forwarded_items_in_chat(
    items: list[dict[str, Any]],
    chat_area: Rect,
) -> list[dict[str, Any]]:
    result = []

    for item in items:
        if not item["text"]:
            continue

        if not contains_forwarded(
            item["text"]
        ):
            continue

        rect = item["rect"]

        if not rect.intersects(
            chat_area
        ):
            continue

        # Do not accept header controls outside the actual message area.
        if (
            rect.cy < chat_area.top
            or rect.cy > chat_area.bottom
        ):
            continue

        result.append(item)

    # Remove duplicates representing the same visible Forwarded line.
    result.sort(
        key=lambda item: (
            item["rect"].top,
            item["rect"].left,
            item["rect"].height,
        )
    )

    deduped = []

    for item in result:
        rect = item["rect"]

        duplicate = False

        for existing in deduped:
            other = existing["rect"]

            if (
                abs(rect.top - other.top) <= 8
                and abs(rect.cy - other.cy) <= 8
                and (
                    item["text"] == existing["text"]
                    or (
                        source_name_from_forwarded(
                            item["text"]
                        )
                        == source_name_from_forwarded(
                            existing["text"]
                        )
                    )
                )
            ):
                # Prefer the smaller/more precise UIA control.
                if (
                    rect.height * rect.width
                    < other.height * other.width
                ):
                    deduped.remove(existing)
                    deduped.append(item)

                duplicate = True
                break

        if not duplicate:
            deduped.append(item)

    return sorted(
        deduped,
        key=lambda item: item["rect"].top,
    )


def ancestor_chain_for_forwarded(
    forwarded_item: dict[str, Any],
    chat_area: Rect,
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    Collect candidate parent containers without V11's strict 76% height
    restriction. A large Telegram post can legitimately occupy almost the
    whole visible chat height.
    """
    current = forwarded_item["control"]
    result = []

    for depth in range(10):
        if current is None:
            break

        rect = rect_of(current)

        if (
            rect is not None
            and rect.intersects(chat_area)
            and rect.width >= 120
            and rect.height >= 24
        ):
            clipped = rect.clipped(chat_area)

            contained = controls_inside_rect(
                items,
                clipped,
            )

            result.append(
                {
                    "control": current,
                    "rect": rect,
                    "clipped_rect": clipped,
                    "items": contained,
                    "forwarded_item": forwarded_item,
                    "ancestor_depth": depth,
                    "origin": "forward-anchor-parent",
                }
            )

        try:
            current = current.parent()
        except Exception:
            break

    return result


def inferred_forward_ranges(
    forwarded_items: list[dict[str, Any]],
    chat_area: Rect,
    settings: dict[str, Any],
) -> list[dict[str, Any]]:
    """
    Treat each visible Forwarded from as the top anchor of a forwarded post.

    The lower boundary is the next Forwarded from anchor. This is especially
    useful for very tall posts where the Forwarded from row is near the top
    but the message itself crosses targetY far below it.
    """
    if not forwarded_items:
        return []

    top_pad = max(
        0,
        settings[
            "forward_anchor_top_pad"
        ],
    )

    bottom_pad = max(
        0,
        settings[
            "forward_anchor_bottom_pad"
        ],
    )

    ranges = []

    for index, item in enumerate(
        forwarded_items
    ):
        rect = item["rect"]

        top = max(
            chat_area.top,
            rect.top - top_pad,
        )

        if (
            index + 1
            < len(forwarded_items)
        ):
            next_rect = (
                forwarded_items[
                    index + 1
                ]["rect"]
            )

            bottom = min(
                chat_area.bottom,
                next_rect.top
                - bottom_pad,
            )
        else:
            bottom = (
                chat_area.bottom
            )

        if bottom <= top:
            bottom = min(
                chat_area.bottom,
                max(
                    rect.bottom + 24,
                    top + 32,
                ),
            )

        ranges.append(
            {
                "forwarded_item": item,
                "range": Rect(
                    chat_area.left,
                    top,
                    chat_area.right,
                    bottom,
                ),
                "source_name": (
                    source_name_from_forwarded(
                        item["text"]
                    )
                ),
                "origin": (
                    "forward-anchor-range"
                ),
            }
        )

    return ranges


def choose_forward_anchor_range(
    ranges: list[dict[str, Any]],
    chat_area: Rect,
) -> dict[str, Any]:
    if not ranges:
        raise RuntimeError(
            "В области сообщений не найден ни один Forwarded from."
        )

    target_y = chat_area.cy

    # First priority: the inferred message range actually contains targetY.
    containing = [
        candidate
        for candidate in ranges
        if candidate[
            "range"
        ].contains_y(
            target_y
        )
    ]

    if containing:
        containing.sort(
            key=lambda candidate: (
                abs(
                    candidate["range"].cy
                    - target_y
                ),
                abs(
                    candidate[
                        "forwarded_item"
                    ]["rect"].top
                    - target_y
                ),
            )
        )

        return containing[0]

    # targetY can technically be inside a visual gap. Then choose the
    # nearest inferred message boundary.
    def distance(candidate):
        rect = candidate[
            "range"
        ]

        return min(
            abs(target_y - rect.top),
            abs(target_y - rect.bottom),
        )

    return min(
        ranges,
        key=distance,
    )


def choose_forward_parent_intersecting_target(
    forwarded_item: dict[str, Any],
    chat_area: Rect,
    items: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """
    Prefer a real UIA ancestor of this Forwarded from whose vertical span
    crosses targetY. Unlike V11, a tall post is allowed.
    """
    target_y = chat_area.cy

    chain = ancestor_chain_for_forwarded(
        forwarded_item,
        chat_area,
        items,
    )

    intersecting = [
        block
        for block in chain
        if block[
            "clipped_rect"
        ].contains_y(
            target_y
        )
    ]

    if not intersecting:
        return None

    # Choose the smallest ancestor that still reaches targetY.
    intersecting.sort(
        key=lambda block: (
            block[
                "clipped_rect"
            ].height,
            block[
                "clipped_rect"
            ].width,
            block[
                "ancestor_depth"
            ],
        )
    )

    return intersecting[0]


# UNSUPPORTED MESSAGE SKIP V35
class UnsupportedMessageError(RuntimeError):
    """The selected forwarded message is unsupported by AyuGram."""
    pass


def is_unsupported_ayugram_message(value: str) -> bool:
    """Match the client's specific placeholder, not arbitrary warning text."""
    if not isinstance(value, str):
        return False
    value = re.sub(r"[\u200b-\u200f\u2060-\u206f\ufeff]", "", value)
    value = re.sub(r"\s+", " ", value).casefold()
    return bool(re.search(
        r"\bthis message is not supported by your version of (?:ayugram|aerogram)\b",
        value,
    ))


def raise_if_unsupported_target_v35(
    forwarded_item: dict[str, Any],
    target_block: dict[str, Any],
    chat_area: Rect,
    index: int,
) -> None:
    # Only the already-selected forwarded item is inspected. Never search
    # the entire chat/window: a neighbouring unsupported post is not evidence.
    if not is_unsupported_ayugram_message(forwarded_item.get("text", "")):
        return
    if not target_block["rect"].contains_y(chat_area.cy):
        raise RuntimeError(
            "Unsupported placeholder seen outside the selected target block; "
            "index remains uncertain."
        )
    raise UnsupportedMessageError(
        "AyuGram unsupported placeholder in selected forwarded message "
        f"index={index}; stage=target-forwarded-item"
    )
# END UNSUPPORTED MESSAGE SKIP V35

class NoChatSelectedError(RuntimeError):
    """
    V23: AyuGram is alive but there is no currently selected chat.
    The center shows "Select a chat to start messaging".

    This is treated as a normal index skip.
    """
    pass


class HiddenSourceError(RuntimeError):
    """
    V22: source exists as Forwarded from, but AyuGram reports that the
    account/source was hidden by the user. This is a normal skip.
    """
    pass


class SpecialTelegramGiveawayError(RuntimeError):
    """
    V27: Telegram's built-in Giveaway Prizes service card.
    It has no normal Copy Text payload and is a normal skip.
    """
    pass


class SourceInaccessibleError(RuntimeError):
    """
    V28: clicking the forwarded source produced Telegram's short toast:
    "Sorry, this channel is not accessible."
    This is a normal skip.
    """
    pass


class NoForwardedFromError(RuntimeError):
    """
    V21: target message exists but is not a forwarded post.
    This is a normal SKIP, not an uncertain/fatal condition.
    """
    pass



class ShortNonForwardReplyError(NoForwardedFromError):
    # SHORT NONFORWARD V34
    # Normal skip for a short reply whose visual Forwarded-from
    # actually belongs to the next Telegram message.
    pass


def is_short_nonforward_reply_v34(
    item: dict[str, Any],
) -> bool:
    # High-confidence only: SHORT + REPLY + NO DIRECT FORWARD.
    rect = item.get("rect")

    if rect is None:
        return False

    if rect.height > 180:
        return False

    item_text = normalized_text(
        item.get("text", "")
    )
    folded = item_text.casefold()

    if not any(
        marker in folded
        for marker in (
            "in reply to",
            "в ответ на",
        )
    ):
        return False

    prefix = folded[:180]

    # Real direct forward: Blaizer Forwarded from SomeChannel ...
    if any(
        pattern in prefix
        for pattern in FORWARDED_PATTERNS
    ):
        return False

    return True

def target_forwarded_from_center(
    window,
    settings: dict[str, Any],
) -> tuple[
    Rect,
    dict[str, Any],
    dict[str, Any],
    list[dict[str, Any]],
]:
    """
    V13 PRIMARY algorithm for the original private chat:

      Forwarded from -> infer/resolve its message -> does that message cross
      targetY?

    This intentionally does NOT start by asking UIA for an arbitrary control
    under the center point.
    """
    items = control_items(
        window,
        stage='target-forwarded',
        budget_seconds=SOURCE_UIA_READ_BUDGET_SECONDS_V56,
    )

    chat_area = detect_chat_area(
        window,
        settings,
        items,
    )

    forwarded = forwarded_items_in_chat(
        items,
        chat_area,
    )

    log(
        "FORWARD ANCHORS V13 count="
        + str(len(forwarded))
        + " "
        + repr(
            [
                {
                    "y": item["rect"].top,
                    "bottom": item["rect"].bottom,
                    "name": source_name_from_forwarded(
                        item["text"]
                    ),
                    "text": item["text"][:110],
                }
                for item in forwarded
            ]
        )
    )

    if not forwarded:
        raise NoForwardedFromError(
            "В целевом сообщении не найден Forwarded from."
        )

    ranges = inferred_forward_ranges(
        forwarded,
        chat_area,
        settings,
    )

    chosen = choose_forward_anchor_range(
        ranges,
        chat_area,
    )

    forwarded_item = chosen[
        "forwarded_item"
    ]

    # SHORT NONFORWARD V34
    if is_short_nonforward_reply_v34(
        forwarded_item
    ):
        log(
            "SHORT NONFORWARD V34 detected "
            f"height={forwarded_item['rect'].height} "
            f"top={forwarded_item['rect'].top} "
            f"bottom={forwarded_item['rect'].bottom} "
            f"text={forwarded_item['text'][:220]!r}"
        )

        raise ShortNonForwardReplyError(
            "Короткий reply без собственного direct Forwarded from; "
            "визуальный Forwarded from ниже относится к соседнему сообщению."
        )

    real_parent = (
        choose_forward_parent_intersecting_target(
            forwarded_item,
            chat_area,
            items,
        )
    )

    if real_parent is not None:
        block = {
            "control": real_parent[
                "control"
            ],
            "rect": real_parent[
                "clipped_rect"
            ],
            "items": real_parent[
                "items"
            ],
            "forwarded_count": 1,
            "text_count": sum(
                1
                for item in real_parent[
                    "items"
                ]
                if item["text"]
            ),
            "origin": (
                "forward-anchor-parent"
            ),
        }
    else:
        # If UIA's parent tree is useless, the anchor-to-next-anchor range
        # still gives us the correct vertical message ownership.
        block_rect = chosen[
            "range"
        ]

        block = {
            "control": forwarded_item[
                "control"
            ],
            "rect": block_rect,
            "items": [
                item
                for item in items
                if block_rect.contains_point(
                    item["rect"].cx,
                    item["rect"].cy,
                )
            ],
            "forwarded_count": 1,
            "text_count": 1,
            "origin": (
                "forward-anchor-range"
            ),
        }

    log(
        "FORWARD TARGET V13 "
        f"targetY={chat_area.cy} "
        f"anchorY={forwarded_item['rect'].top} "
        f"range="
        f"{chosen['range'].top}-"
        f"{chosen['range'].bottom} "
        f"block="
        f"{block['rect'].left},"
        f"{block['rect'].top},"
        f"{block['rect'].right},"
        f"{block['rect'].bottom} "
        f"origin={block['origin']!r} "
        f"source_name="
        f"{source_name_from_forwarded(forwarded_item['text'])!r}"
    )

    return (
        chat_area,
        block,
        forwarded_item,
        items,
    )


def clickable_source_control_for_anchor(
    forwarded_item: dict[str, Any],
    block: dict[str, Any],
    settings: dict[str, Any],
) -> dict[str, Any] | None:
    """
    Find a clickable Sender/Hyperlink on the ACTUAL Forwarded-from row.

    Important V14 fix:
    forwarded_item may span the entire huge post, so rect.cy can be hundreds
    of pixels below the visible Forwarded-from line. The visible line begins
    at rect.top. Therefore all matching is based on:

        rowY = rect.top + ForwardRowYOffsetPx
    """
    anchor = forwarded_item[
        "rect"
    ]

    row_y = (
        anchor.top
        + settings[
            "forward_row_y_offset"
        ]
    )

    band = max(
        12,
        settings[
            "forward_row_control_band"
        ],
    )

    candidates = []

    for item in block[
        "items"
    ]:
        if item is forwarded_item:
            continue

        rect = item["rect"]

        if abs(
            rect.cy - row_y
        ) > band:
            continue

        # Source/avatar should be on the same message row, not in another
        # part of the giant card.
        if (
            rect.right
            < anchor.left - 12
            or rect.left
            > anchor.left + 360
        ):
            continue

        kind = (
            item["type"]
            .lower()
        )

        name = normalized_text(
            item["text"]
        )

        low = name.lower()

        generic = (
            low in GENERIC_SOURCE_LABELS
            or low.startswith(
                "sender"
            )
            or low.startswith(
                "author"
            )
        )

        # UIA may expose the avatar/sender as a generic Sender button.
        clickable_bonus = (
            -100
            if kind in {
                "hyperlink",
                "button",
            }
            else 0
        )

        generic_bonus = (
            -60
            if generic
            else 0
        )

        # Prefer controls just to the right of the literal
        # "Forwarded from" text rather than far-away controls.
        expected_x = (
            anchor.left
            + settings[
                "forward_icon_x_offset"
            ]
        )

        score = (
            abs(
                rect.cy
                - row_y
            )
            * 5
            + abs(
                rect.cx
                - expected_x
            )
            * 0.8
            + clickable_bonus
            + generic_bonus
        )

        candidates.append(
            (
                score,
                item,
            )
        )

    if not candidates:
        return None

    candidates.sort(
        key=lambda row: row[0]
    )

    best = candidates[0][1]

    log(
        "FORWARD ROW CONTROL V14 "
        f"rowY={row_y} "
        f"rect="
        f"{best['rect'].left},"
        f"{best['rect'].top},"
        f"{best['rect'].right},"
        f"{best['rect'].bottom} "
        f"type={best['type']!r} "
        f"text={best['text']!r}"
    )

    return best

def header_signature(
    window,
    chat_area: Rect,
) -> tuple[str, ...]:
    """
    Texts in Telegram's top chat header only.
    This excludes the forwarded post body, where source_channel_name also
    appears, so we can tell whether navigation really happened.
    """
    items = control_items(
        window,
        stage='source-transition-header',
        budget_seconds=SOURCE_UIA_READ_BUDGET_SECONDS_V56,
    )

    values = []

    header_bottom = (
        chat_area.top + 6
    )

    for item in items:
        rect = item["rect"]

        if not item["text"]:
            continue

        if rect.bottom > header_bottom:
            continue

        if rect.right < chat_area.left:
            continue

        if rect.left > chat_area.right:
            continue

        value = normalized_text(
            item["text"]
        )

        if not value:
            continue

        values.append(
            value
        )

    return tuple(
        sorted(
            set(values)
        )
    )


def normalized_compare_text(
    value: str,
) -> str:
    return re.sub(
        r"\s+",
        " ",
        normalized_text(value)
        .lower()
    ).strip()


def source_name_visible_in_header(
    source_name: str,
    signature: tuple[str, ...],
) -> bool:
    target = normalized_compare_text(
        source_name
    )

    if not target:
        return False

    for value in signature:
        candidate = (
            normalized_compare_text(
                value
            )
        )

        if (
            target in candidate
            or candidate in target
        ):
            # Avoid matching meaningless one-character controls.
            if len(candidate) >= 3:
                return True

    return False


HIDDEN_SOURCE_PHRASES = (
    "the account was hidden by the user.",
    "the account was hidden by the user",
)


def hidden_source_uia_visible(
    window,
) -> bool:
    for item in control_items(
        window
    ):
        value = normalized_text(
            item.get(
                "text",
                "",
            )
        ).casefold()

        if any(
            phrase in value
            for phrase in HIDDEN_SOURCE_PHRASES
        ):
            log(
                "HIDDEN SOURCE UIA V22 "
                f"text={item['text']!r}"
            )
            return True

    return False


def hidden_source_visual_match(
    window,
    click_point: tuple[int, int],
    settings: dict[str, Any],
) -> tuple[
    bool,
    float,
    Rect | None,
]:
    template = load_unicode_gray_image(
        settings[
            "hidden_source_tooltip_path"
        ]
    )

    gray, window_rect = (
        screenshot_gray_and_rect(
            window
        )
    )

    click_x, click_y = click_point

    area = Rect(
        max(
            window_rect.left,
            click_x
            - settings[
                "hidden_source_radius_x"
            ],
        ),
        max(
            window_rect.top,
            click_y
            - settings[
                "hidden_source_radius_y"
            ],
        ),
        min(
            window_rect.right,
            click_x
            + settings[
                "hidden_source_radius_x"
            ],
        ),
        min(
            window_rect.bottom,
            click_y
            + settings[
                "hidden_source_radius_y"
            ],
        ),
    )

    roi = gray[
        area.top - window_rect.top:
        area.bottom - window_rect.top,
        area.left - window_rect.left:
        area.right - window_rect.left,
    ]

    if (
        roi.size == 0
        or roi.shape[0] < 8
        or roi.shape[1] < 30
    ):
        return (
            False,
            0.0,
            None,
        )

    minimum = max(
        0.40,
        settings[
            "hidden_source_min_scale"
        ],
    )
    maximum = max(
        minimum,
        settings[
            "hidden_source_max_scale"
        ],
    )
    step = max(
        0.01,
        settings[
            "hidden_source_scale_step"
        ],
    )

    best = None
    scale = minimum

    while scale <= maximum + 1e-9:
        width = max(
            12,
            int(
                round(
                    template.shape[1]
                    * scale
                )
            ),
        )
        height = max(
            5,
            int(
                round(
                    template.shape[0]
                    * scale
                )
            ),
        )

        if (
            width > roi.shape[1]
            or height > roi.shape[0]
        ):
            scale += step
            continue

        resized = cv2.resize(
            template,
            (
                width,
                height,
            ),
            interpolation=(
                cv2.INTER_AREA
                if scale < 1.0
                else cv2.INTER_CUBIC
            ),
        )

        result = cv2.matchTemplate(
            roi,
            resized,
            cv2.TM_CCOEFF_NORMED,
        )

        (
            _min_value,
            max_value,
            _min_location,
            max_location,
        ) = cv2.minMaxLoc(
            result
        )

        candidate = {
            "score": float(
                max_value
            ),
            "scale": float(
                scale
            ),
            "x": int(
                max_location[0]
            ),
            "y": int(
                max_location[1]
            ),
            "width": width,
            "height": height,
        }

        if (
            best is None
            or candidate[
                "score"
            ]
            > best[
                "score"
            ]
        ):
            best = candidate

        scale += step

    if best is None:
        return (
            False,
            0.0,
            None,
        )

    box = Rect(
        area.left
        + best["x"],
        area.top
        + best["y"],
        area.left
        + best["x"]
        + best["width"],
        area.top
        + best["y"]
        + best["height"],
    )

    valid = (
        best["score"]
        >= settings[
            "hidden_source_threshold"
        ]
    )

    if valid:
        log(
            "HIDDEN SOURCE VISUAL V22 "
            f"score={best['score']:.4f} "
            f"scale={best['scale']:.2f} "
            f"box="
            f"{box.left},"
            f"{box.top},"
            f"{box.right},"
            f"{box.bottom}"
        )

    return (
        valid,
        best["score"],
        box,
    )


def hidden_source_visible(
    window,
    click_point: tuple[int, int],
    settings: dict[str, Any],
) -> bool:
    if hidden_source_uia_visible(
        window
    ):
        return True

    try:
        visible, _score, _box = (
            hidden_source_visual_match(
                window,
                click_point,
                settings,
            )
        )
        return visible
    except RecoverableScannerUncertainError:
        raise
    except Exception as exception:
        log(
            "HIDDEN SOURCE DETECTOR V22 "
            f"visual_error={exception!r}"
        )
        return False


def capture_visible_window_gray_v30(
    window,
) -> tuple[
    np.ndarray,
    Rect,
]:
    """
    V30: capture what is ACTUALLY visible on the desktop.

    This intentionally does NOT use window.capture_as_image().
    Short Telegram toast overlays may disappear before heavy UIA finishes,
    so the visible screen is sampled immediately after the click.
    """
    window_rect = rect_of(
        window
    )

    if window_rect is None:
        raise RuntimeError(
            "V30: cannot determine Telegram window rect."
        )

    bbox = (
        int(window_rect.left),
        int(window_rect.top),
        int(window_rect.right),
        int(window_rect.bottom),
    )

    image = capture_with_screen_grab_retry(
        lambda: ImageGrab.grab(
            bbox=bbox,
            all_screens=True,
        )
    ).convert(
        "RGB"
    )

    array = np.array(
        image
    )

    gray = cv2.cvtColor(
        array,
        cv2.COLOR_RGB2GRAY,
    )

    return (
        gray,
        window_rect,
    )


def match_toast_template_v30(
    gray: np.ndarray,
    window_rect: Rect,
    template_path: Path,
    threshold: float,
    min_scale: float,
    max_scale: float,
    scale_step: float,
    settings: dict[str, Any],
) -> tuple[
    bool,
    float,
    float,
    Rect | None,
]:
    template = cached_unicode_gray_image_v29(
        template_path
    )

    margin_x = int(
        window_rect.width
        * settings[
            "source_toast_visual_margin_x_pct"
        ]
        / 100.0
    )
    margin_y = int(
        window_rect.height
        * settings[
            "source_toast_visual_margin_y_pct"
        ]
        / 100.0
    )

    area = Rect(
        window_rect.left + margin_x,
        window_rect.top + margin_y,
        window_rect.right - margin_x,
        window_rect.bottom - margin_y,
    )

    roi = gray[
        area.top - window_rect.top:
        area.bottom - window_rect.top,
        area.left - window_rect.left:
        area.right - window_rect.left,
    ]

    if roi.size == 0:
        return (
            False,
            0.0,
            1.0,
            None,
        )

    best_score = 0.0
    best_scale = 1.0
    best_xy = (
        0,
        0,
    )
    best_size = (
        0,
        0,
    )

    scale = min_scale
    step = max(
        0.05,
        scale_step,
    )

    while (
        scale
        <= max_scale
        + 1e-9
    ):
        width = max(
            30,
            int(
                round(
                    template.shape[1]
                    * scale
                )
            ),
        )
        height = max(
            10,
            int(
                round(
                    template.shape[0]
                    * scale
                )
            ),
        )

        if (
            width
            <= roi.shape[1]
            and height
            <= roi.shape[0]
        ):
            resized = cv2.resize(
                template,
                (
                    width,
                    height,
                ),
                interpolation=(
                    cv2.INTER_AREA
                    if scale < 1.0
                    else cv2.INTER_CUBIC
                ),
            )

            result = cv2.matchTemplate(
                roi,
                resized,
                cv2.TM_CCOEFF_NORMED,
            )

            (
                _min_value,
                max_value,
                _min_location,
                max_location,
            ) = cv2.minMaxLoc(
                result
            )

            if (
                float(max_value)
                > best_score
            ):
                best_score = float(
                    max_value
                )
                best_scale = float(
                    scale
                )
                best_xy = max_location
                best_size = (
                    width,
                    height,
                )

        scale += step

    if best_score < threshold:
        return (
            False,
            best_score,
            best_scale,
            None,
        )

    box = Rect(
        area.left + best_xy[0],
        area.top + best_xy[1],
        area.left + best_xy[0] + best_size[0],
        area.top + best_xy[1] + best_size[1],
    )

    return (
        True,
        best_score,
        best_scale,
        box,
    )


def missing_toast_match_v31(
    gray: np.ndarray,
    window_rect: Rect,
    settings: dict[str, Any],
) -> tuple[
    bool,
    float,
    float,
    Rect | None,
]:
    """V31 visual match for AyuGram's transient missing-message toast."""
    return match_toast_template_v30(
        gray,
        window_rect,
        settings["missing_toast_template_path"],
        settings["missing_toast_threshold"],
        settings["missing_toast_min_scale"],
        settings["missing_toast_max_scale"],
        settings["missing_toast_scale_step"],
        settings,
    )


# V66: evidence is best-effort; failures never mask the original scanner exception.
_V66_LAST_MOUSE_CLICK = None


def v66_toast_evidence(window, gray, rect, label, *, score=None, box=None):
    try:
        from PIL import ImageDraw
        import json as _json
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        safe_label = re.sub(r"[^a-zA-Z0-9_-]", "_", label)[:50]
        folder = LOGS_DIR / "Reports" / "evidence" / f"index_{_current_index_text()}"
        folder.mkdir(parents=True, exist_ok=True)
        image = Image.fromarray(cv2.cvtColor(gray, cv2.COLOR_GRAY2RGB))
        draw = ImageDraw.Draw(image)
        if box is not None:
            # Template rectangles are in screen coordinates. Mark the actual detection.
            draw.rectangle((box.left - rect.left, box.top - rect.top,
                            box.right - rect.left, box.bottom - rect.top),
                           outline="red", width=4)
        click = _V66_LAST_MOUSE_CLICK
        if click is not None and time.monotonic() - click[2] <= 5.0:
            x, y, _ = click
            x -= rect.left
            y -= rect.top
            if 0 <= x < image.width and 0 <= y < image.height:
                draw.ellipse((x-15, y-15, x+15, y+15), outline="yellow", width=5)
                draw.line((x-23,y,x+23,y), fill="yellow", width=3)
                draw.line((x,y-23,x,y+23), fill="yellow", width=3)
        dest = folder / f"{stamp}_{safe_label}.png"
        image.save(dest)
        sidecar = dest.with_suffix(".json")
        sidecar.write_text(_json.dumps({"label": label, "index": _current_index_text(),
            "score": score, "template_rect": ([box.left,box.top,box.right,box.bottom] if box else None),
            "last_click": (list(click[:2]) if click and time.monotonic() - click[2] <= 5.0 else None), "window_rect": [rect.left,rect.top,rect.right,rect.bottom],
            "note": "Last mouse click is not necessarily the deep-link navigation target"}, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"V66 EVIDENCE index={_current_index_text()} label={label} path={dest}")
    except Exception as exc:
        try: log(f"V66 EVIDENCE NONFATAL error={exc!r}")
        except Exception: pass


def v66_write_error_report(index: int, reason: str) -> None:
    """Best-effort immediate Markdown report; cannot affect scanner state."""
    try:
        import json as _json
        folder = LOGS_DIR / "Reports" / "errors" / f"index_{index}"
        folder.mkdir(parents=True, exist_ok=True)
        image_dir = LOGS_DIR / "Reports" / "evidence" / f"index_{index}"
        images = sorted(image_dir.glob("*.png"), key=lambda x: x.stat().st_mtime)[-12:] if image_dir.exists() else []
        report = folder / "REPORT.md"
        line = f"- {datetime.now().isoformat(timespec='seconds')} — `{reason}`"
        if not report.exists():
            report.write_text(
                f"# Ошибка сканирования: индекс {index}\n\n"
                "## По-простому\n\n"
                "При обработке этого индекса возникла неопределённость. "
                "Сканер сохранил позицию или использовал существующую очередь V63; "
                "причину проверяйте по логам и кадрам ниже.\n\n"
                "## Попытки\n\n", encoding="utf-8")
        with report.open('a', encoding='utf-8') as stream:
            stream.write(line + "\n")
            if images:
                stream.write("\n## Последние подтверждённые кадры\n\n")
                for pic in images:
                    stream.write(f"![Кадр](../../evidence/index_{index}/{pic.name})\n\n")
    except Exception as e:
        try: log(f"V66 REPORT NONFATAL index={index} error={e!r}")
        except Exception: pass


def wait_missing_toast_clear_v31(
    window,
    settings: dict[str, Any],
) -> None:
    """
    After a V31 hit, wait for the *same* transient toast to disappear.

    Without this drain, the next index could see the previous toast and be
    falsely classified as missing before its own tg:// navigation completes.
    """
    deadline = (
        time.perf_counter()
        + settings["missing_toast_clear_timeout"]
    )
    checks = 0
    # A Telegram toast can remain visible for more than the old ~1.6s budget.
    # A bounded extra wait prevents a transient toast from becoming pipeline-fatal.
    deadline = max(deadline, time.perf_counter() + 7.0)

    while time.perf_counter() < deadline:
        check_index_timeout()
        try:
            gray, window_rect = capture_visible_window_gray_v30(
                window
            )
            matched, _score, _scale, _box = missing_toast_match_v31(
                gray,
                window_rect,
                settings,
            )
            if checks < 15 or checks % 5 == 0:
                v66_toast_evidence(window, gray, window_rect,
                    f"clear_check_{checks + 1}_{'present' if matched else 'gone'}",
                    score=float(_score), box=_box)
            log(f"V66 TOAST CLEAR CHECK index={_current_index_text()} "
                f"check={checks + 1} matched={matched} score={float(_score):.4f}")
        except RecoverableScannerUncertainError:
            raise
        except Exception as exception:
            log(
                "MISSING TOAST CLEAR V31 "
                f"capture_error={exception!r} "
                "result='uncertain'"
            )
            raise StaleMissingToastError(
                "missing_toast_clear_capture_failed"
            ) from exception

        checks += 1

        if not matched:
            log(
                "MISSING TOAST CLEAR V31 "
                f"result='cleared' checks={checks}"
            )
            return

        time.sleep(
            max(
                0.05,
                settings["missing_toast_visual_poll"],
            )
        )

    log(
        "MISSING TOAST CLEAR V48 "
        "result='timeout_uncertain' "
        f"checks={checks}"
    )
    # A persistent toast may be from a preceding deep link.  Counting it
    # again would manufacture independent missing indices.  Preserve the
    # checkpoint and let the existing recoverable scanner retry handle it.
    raise StaleMissingToastError("missing_toast_not_cleared")


def ensure_no_stale_missing_toast_v48(
    window,
    settings: dict[str, Any],
) -> None:
    """Pre-navigation guard: do not start a new index with a stale toast."""
    if not settings["missing_toast_template_path"].exists():
        # Preserve the pre-existing legacy behavior if the template is absent.
        return

    check_index_timeout()
    try:
        window.set_focus()
    except Exception as exception:
        log(
            "MISSING TOAST PREFLIGHT V48 "
            f"focus_error={exception!r}"
        )
        raise StaleMissingToastError(
            "missing_toast_preflight_focus_failed"
        ) from exception

    try:
        gray, window_rect = capture_visible_window_gray_v30(window)
        matched, score, _scale, _box = missing_toast_match_v31(
            gray, window_rect, settings,
        )
    except RecoverableScannerUncertainError:
        raise
    except Exception as exception:
        log(
            "MISSING TOAST PREFLIGHT V48 "
            f"capture_error={exception!r}"
        )
        raise StaleMissingToastError(
            "missing_toast_preflight_capture_failed"
        ) from exception

    if matched:
        log(
            "MISSING TOAST PREFLIGHT V48 "
            f"result='stale_before_navigation' score={score:.4f}"
        )
        # Wait for the old toast to disappear BEFORE issuing the next link.
        # A failed drain is recoverable uncertainty, never a new 'missing'.
        wait_missing_toast_clear_v31(window, settings)
    else:
        log("MISSING TOAST PREFLIGHT V48 result='clear'")


def watch_missing_message_toast_v31(
    window,
    settings: dict[str, Any],
    timeout: float,
) -> bool:
    """
    V31 early missing detector.

    AyuGram shows "Message doesn't exist." only briefly when a requested
    private-post index does not exist.  The old scanner slept first and then
    performed heavy UIA enumeration, so the toast was already gone and the
    last real message was parsed again as if it belonged to the new index.

    This watcher consumes the existing AyuGramOpenDelayMs interval: it does
    not add another full delay to normal successful indices.
    """
    timeout = max(0.0, float(timeout))
    started = time.perf_counter()
    deadline = started + timeout
    captures = 0
    best_score = 0.0
    template_path = settings["missing_toast_template_path"]

    if not template_path.exists():
        log(
            "MISSING TOAST WATCH V31 "
            "result='template-missing' "
            f"path={str(template_path)!r}; "
            "falling_back_to_legacy_detector=True"
        )
        remaining = deadline - time.perf_counter()
        if remaining > 0:
            time.sleep(remaining)
        return False

    # Deep links normally foreground AyuGram themselves, but an immediate
    # focus request makes visible-screen capture deterministic when another
    # app was active before the scanner opened the index.
    try:
        window.set_focus()
    except Exception:
        pass

    while time.perf_counter() < deadline:
        check_index_timeout()
        iteration_started = time.perf_counter()

        try:
            gray, window_rect = capture_visible_window_gray_v30(
                window
            )
            matched, score, scale, box = missing_toast_match_v31(
                gray,
                window_rect,
                settings,
            )
        except RecoverableScannerUncertainError:
            raise
        except Exception as exception:
            log(
                "MISSING TOAST WATCH V31 "
                f"capture_error={exception!r}; "
                "falling_back_to_legacy_detector=True"
            )
            remaining = deadline - time.perf_counter()
            if remaining > 0:
                time.sleep(remaining)
            return False

        captures += 1
        best_score = max(best_score, float(score))

        if matched:
            box_text = "none"
            if box is not None:
                box_text = (
                    f"{box.left},{box.top},"
                    f"{box.right},{box.bottom}"
                )

            elapsed_total = time.perf_counter() - started
            log(
                "MISSING TOAST DETECTED V31 "
                "kind='message_doesnt_exist' "
                f"score={score:.4f} "
                f"scale={scale:.2f} "
                f"box={box_text} "
                f"captures={captures} "
                f"elapsed={elapsed_total:.3f}s"
            )

            v66_toast_evidence(window, gray, window_rect,
                "detected_toast", score=float(score), box=box)

            # Prevent the same toast from contaminating the next index.
            wait_missing_toast_clear_v31(
                window,
                settings,
            )
            return True

        elapsed = time.perf_counter() - iteration_started
        sleep_for = (
            settings["missing_toast_visual_poll"]
            - elapsed
        )
        if sleep_for > 0:
            time.sleep(sleep_for)

    elapsed_total = time.perf_counter() - started
    log(
        "MISSING TOAST WATCH V31 "
        "result='no-toast' "
        f"captures={captures} "
        f"best_score={best_score:.4f} "
        f"elapsed={elapsed_total:.3f}s"
    )
    return False


def capture_source_toast_center_gray_v33(
    window,
) -> tuple[
    np.ndarray,
    Rect,
]:
    """
    V33: very small/fast visible-screen capture around the CENTER of
    the AyuGram/Telegram window.

    The inaccessible-channel toast is centered and can live for only about
    one second.  Capturing the whole window and template-matching before the
    next capture can miss it.  V33 captures a burst first and analyzes later.
    """
    window_rect = rect_of(window)

    if window_rect is None:
        raise RuntimeError(
            "V33: cannot determine Telegram window rect."
        )

    crop_width = min(
        window_rect.width,
        max(
            520,
            int(round(window_rect.width * 0.60)),
        ),
    )
    crop_height = min(
        window_rect.height,
        max(
            220,
            int(round(window_rect.height * 0.30)),
        ),
    )

    left = int(window_rect.cx - crop_width // 2)
    top = int(window_rect.cy - crop_height // 2)
    right = int(left + crop_width)
    bottom = int(top + crop_height)

    area = Rect(
        left,
        top,
        right,
        bottom,
    )

    image = capture_with_screen_grab_retry(
        lambda: ImageGrab.grab(
            bbox=(
                area.left,
                area.top,
                area.right,
                area.bottom,
            ),
            all_screens=True,
        )
    ).convert("RGB")

    array = np.array(image)
    gray = cv2.cvtColor(
        array,
        cv2.COLOR_RGB2GRAY,
    )

    return gray, area


def save_source_toast_center_match_v33(
    gray: np.ndarray,
    *,
    kind: str,
    frame_number: int,
) -> Path | None:
    """Save only the frame that actually matched, for later diagnostics."""
    try:
        LOGS_DIR.mkdir(
            parents=True,
            exist_ok=True,
        )
        stamp = datetime.now().strftime(
            "%Y%m%d_%H%M%S_%f"
        )
        path = (
            LOGS_DIR
            / (
                f"source_toast_v33_{kind}_"
                f"frame{frame_number}_{stamp}.png"
            )
        )
        Image.fromarray(gray).save(path)
        log(
            "SOURCE TOAST BURST V33 "
            f"saved_match={str(path)!r}"
        )
        return path
    except Exception as exception:
        log(
            "SOURCE TOAST BURST V33 "
            f"save_match_error={exception!r}"
        )
        return None


def watch_transient_source_toasts_v33(
    window,
    settings: dict[str, Any],
    *,
    source_name: str,
    click_point: tuple[int, int] | None,
) -> None:
    """
    V33 center-burst toast detector.

    IMPORTANT ORDER:
      1. immediately after the left click, capture several CENTER crops;
      2. do NOT template-match between captures;
      3. only after the burst is complete, analyze the buffered frames.

    This prevents expensive template matching from consuming the entire
    lifetime of Telegram's short "Sorry, this channel is not accessible."
    toast before a second screenshot can be taken.
    """
    # Absolute offsets from function entry (called immediately after click).
    # The failing real run showed the toast roughly around the 1-second mark,
    # so the burst deliberately brackets that moment densely.
    offsets = (
        0.08,
        0.18,
        0.30,
        0.45,
        0.65,
        0.90,
        1.20,
        1.55,
    )

    started = time.perf_counter()
    frames: list[tuple[int, float, str, np.ndarray, Rect]] = []

    point_text = (
        "none"
        if click_point is None
        else f"{click_point[0]},{click_point[1]}"
    )

    log(
        "SOURCE TOAST BURST V33 "
        "result='start' "
        f"frames_planned={len(offsets)} "
        "center_width_pct=60 "
        "center_height_pct=30 "
        f"click={point_text} "
        f"source_name={source_name!r}"
    )

    # CAPTURE PHASE: intentionally no template matching here.
    for frame_number, target_offset in enumerate(offsets, start=1):
        check_index_timeout()

        remaining = (
            started
            + target_offset
            - time.perf_counter()
        )
        if remaining > 0:
            time.sleep(remaining)

        try:
            gray, area = capture_source_toast_center_gray_v33(
                window
            )
        except RecoverableScannerUncertainError:
            raise
        except Exception as exception:
            log(
                "SOURCE TOAST BURST V33 "
                f"frame={frame_number} "
                f"capture_error={exception!r}"
            )
            continue

        elapsed = time.perf_counter() - started
        captured_at = now_iso()
        frames.append(
            (
                frame_number,
                elapsed,
                captured_at,
                gray,
                area,
            )
        )

        log(
            "SOURCE TOAST BURST V33 "
            f"frame={frame_number} "
            f"captured_at={captured_at!r} "
            f"elapsed={elapsed:.3f}s "
            f"area={area.left},{area.top},"
            f"{area.right},{area.bottom} "
            f"size={gray.shape[1]}x{gray.shape[0]}"
        )

    # ANALYZE PHASE: only now do the expensive matching.
    best_inaccessible_score = 0.0
    best_inaccessible_scale = 1.0
    best_hidden_score = 0.0
    best_hidden_scale = 1.0

    for (
        frame_number,
        elapsed,
        captured_at,
        gray,
        area,
    ) in frames:
        hidden_match = match_toast_template_v30(
            gray,
            area,
            settings[
                "hidden_source_fast_template_path"
            ],
            settings[
                "hidden_source_fast_threshold"
            ],
            settings[
                "hidden_source_fast_min_scale"
            ],
            settings[
                "hidden_source_fast_max_scale"
            ],
            settings[
                "hidden_source_fast_scale_step"
            ],
            settings,
        )

        if hidden_match[1] > best_hidden_score:
            best_hidden_score = float(hidden_match[1])
            best_hidden_scale = float(hidden_match[2])

        inaccessible_match = match_toast_template_v30(
            gray,
            area,
            settings[
                "source_inaccessible_template_path"
            ],
            settings[
                "source_inaccessible_threshold"
            ],
            settings[
                "source_inaccessible_min_scale"
            ],
            settings[
                "source_inaccessible_max_scale"
            ],
            settings[
                "source_inaccessible_scale_step"
            ],
            settings,
        )

        if inaccessible_match[1] > best_inaccessible_score:
            best_inaccessible_score = float(inaccessible_match[1])
            best_inaccessible_scale = float(inaccessible_match[2])

        log(
            "SOURCE TOAST BURST MATCH V33 "
            f"frame={frame_number} "
            f"captured_at={captured_at!r} "
            f"elapsed={elapsed:.3f}s "
            f"hidden_score={float(hidden_match[1]):.4f} "
            f"hidden_scale={float(hidden_match[2]):.2f} "
            f"inaccessible_score={float(inaccessible_match[1]):.4f} "
            f"inaccessible_scale={float(inaccessible_match[2]):.2f}"
        )

        if hidden_match[0]:
            save_source_toast_center_match_v33(
                gray,
                kind="hidden_source",
                frame_number=frame_number,
            )
            log(
                "HIDDEN SOURCE DETECTED V33 "
                "stage='center-burst' "
                "method='visible-screen-buffered' "
                f"frame={frame_number} "
                f"score={float(hidden_match[1]):.4f} "
                f"source_name={source_name!r}"
            )
            raise HiddenSourceError(
                "The account was hidden by the user."
            )

        if inaccessible_match[0]:
            save_source_toast_center_match_v33(
                gray,
                kind="source_inaccessible",
                frame_number=frame_number,
            )
            log(
                "SOURCE INACCESSIBLE DETECTED V33 "
                "stage='center-burst' "
                "method='visible-screen-buffered' "
                f"frame={frame_number} "
                f"score={float(inaccessible_match[1]):.4f} "
                f"scale={float(inaccessible_match[2]):.2f} "
                f"source_name={source_name!r}"
            )
            raise SourceInaccessibleError(
                "Sorry, this channel is not accessible."
            )

    elapsed_total = time.perf_counter() - started
    log(
        "SOURCE TOAST BURST V33 "
        "result='no-toast' "
        f"frames_captured={len(frames)} "
        f"elapsed={elapsed_total:.3f}s "
        f"best_inaccessible_score={best_inaccessible_score:.4f} "
        f"best_inaccessible_scale={best_inaccessible_scale:.2f} "
        f"best_hidden_score={best_hidden_score:.4f} "
        f"best_hidden_scale={best_hidden_scale:.2f} "
        f"source_name={source_name!r}"
    )


_V29_TEMPLATE_CACHE: dict[str, np.ndarray] = {}


def cached_unicode_gray_image_v29(
    path: Path,
) -> np.ndarray:
    key = str(path)

    cached = _V29_TEMPLATE_CACHE.get(
        key
    )

    if cached is not None:
        return cached

    image = load_unicode_gray_image(
        path
    )

    _V29_TEMPLATE_CACHE[
        key
    ] = image

    return image


def hidden_source_fast_visual_visible(
    window,
    settings: dict[str, Any],
) -> bool:
    """
    V29 fast visual fallback for Telegram's short-lived toast:

        The account was hidden by the user.

    Unlike V22, this does NOT depend on a radius around the click point.
    The toast can appear slightly away from the clicked Forwarded-from icon.

    The template is cached so repeated checks during the ~1 second toast
    do not repeatedly decode the PNG.
    """
    try:
        template = cached_unicode_gray_image_v29(
            settings[
                "hidden_source_fast_template_path"
            ]
        )
        gray, window_rect = screenshot_gray_and_rect(
            window
        )
    except RecoverableScannerUncertainError:
        raise
    except Exception as exception:
        log(
            "HIDDEN SOURCE FAST VISUAL V29 "
            f"load_error={exception!r}"
        )
        return False

    # The toast is rendered over Telegram's center pane. Search most of the
    # window rather than assuming it is centered on the original click.
    margin_x = int(
        window_rect.width
        * 0.08
    )
    margin_y = int(
        window_rect.height
        * 0.06
    )

    area = Rect(
        window_rect.left
        + margin_x,
        window_rect.top
        + margin_y,
        window_rect.right
        - margin_x,
        window_rect.bottom
        - margin_y,
    )

    roi = gray[
        area.top
        - window_rect.top:
        area.bottom
        - window_rect.top,
        area.left
        - window_rect.left:
        area.right
        - window_rect.left,
    ]

    if roi.size == 0:
        return False

    best_score = 0.0
    best_scale = 1.0
    best_xy = (
        0,
        0,
    )
    best_size = (
        0,
        0,
    )

    scale = settings[
        "hidden_source_fast_min_scale"
    ]
    maximum = settings[
        "hidden_source_fast_max_scale"
    ]
    step = max(
        0.05,
        settings[
            "hidden_source_fast_scale_step"
        ],
    )

    while (
        scale
        <= maximum
        + 1e-9
    ):
        width = max(
            50,
            int(
                round(
                    template.shape[1]
                    * scale
                )
            ),
        )
        height = max(
            12,
            int(
                round(
                    template.shape[0]
                    * scale
                )
            ),
        )

        if (
            width
            <= roi.shape[1]
            and height
            <= roi.shape[0]
        ):
            resized = cv2.resize(
                template,
                (
                    width,
                    height,
                ),
                interpolation=(
                    cv2.INTER_AREA
                    if scale < 1.0
                    else cv2.INTER_CUBIC
                ),
            )

            result = cv2.matchTemplate(
                roi,
                resized,
                cv2.TM_CCOEFF_NORMED,
            )

            (
                _min_value,
                max_value,
                _min_location,
                max_location,
            ) = cv2.minMaxLoc(
                result
            )

            if (
                float(max_value)
                > best_score
            ):
                best_score = float(
                    max_value
                )
                best_scale = float(
                    scale
                )
                best_xy = max_location
                best_size = (
                    width,
                    height,
                )

        scale += step

    if (
        best_score
        < settings[
            "hidden_source_fast_threshold"
        ]
    ):
        return False

    box = Rect(
        area.left
        + best_xy[0],
        area.top
        + best_xy[1],
        area.left
        + best_xy[0]
        + best_size[0],
        area.top
        + best_xy[1]
        + best_size[1],
    )

    log(
        "HIDDEN SOURCE FAST VISUAL V29 "
        f"score={best_score:.4f} "
        f"scale={best_scale:.2f} "
        f"box="
        f"{box.left},"
        f"{box.top},"
        f"{box.right},"
        f"{box.bottom}"
    )

    return True


def raise_if_hidden_source_v29(
    window,
    settings: dict[str, Any],
    *,
    source_name: str,
    click_point: tuple[int, int] | None,
    stage: str,
    visual_fallback: bool,
) -> None:
    """
    V29: catch the hidden-account toast while it is still alive.

    UIA check is cheap and is performed every poll.
    Visual check is only requested by the caller after a transition has
    failed to verify, so normal accessible channels do not pay the full
    template-matching cost.
    """
    visible = hidden_source_uia_visible(
        window
    )

    method = (
        "uia"
        if visible
        else ""
    )

    if (
        not visible
        and visual_fallback
    ):
        visible = (
            hidden_source_fast_visual_visible(
                window,
                settings,
            )
        )

        if visible:
            method = "visual"

    if not visible:
        return

    point_text = (
        "none"
        if click_point is None
        else (
            f"{click_point[0]},"
            f"{click_point[1]}"
        )
    )

    log(
        "HIDDEN SOURCE DETECTED V29 "
        f"stage={stage!r} "
        f"method={method!r} "
        f"source_name={source_name!r} "
        f"click={point_text}"
    )

    # Preserve V22 marker because scan_one already treats HiddenSourceError
    # as the normal hidden-source skip.
    log(
        "HIDDEN SOURCE DETECTED V22 "
        f"source_name={source_name!r} "
        f"click={point_text}"
    )

    raise HiddenSourceError(
        "The account was hidden by the user."
    )


SOURCE_INACCESSIBLE_PHRASES = (
    "sorry, this channel is not accessible.",
    "sorry, this channel is not accessible",
)


def is_special_telegram_giveaway_target(
    forwarded_item: dict[str, Any],
) -> bool:
    """V27 strict target-side detection for Telegram Giveaway service cards."""
    text = normalized_text(
        forwarded_item.get("text", "")
    )
    low = text.casefold()
    source_name = source_name_from_forwarded(text)
    source_low = normalized_text(source_name).casefold()

    if not source_low.endswith("giveaway prizes"):
        return False

    if (
        "forwarded from" not in low
        or "giveaway prizes" not in low
    ):
        return False

    service_hits = sum(
        token in low
        for token in (
            " received ",
            "received at",
            "received edited at",
            " views",
        )
    )

    if service_hits < 1:
        return False

    # A normal media/caption post should not be classified as the service card.
    normal_media_markers = (
        " photo,",
        " video,",
        " video message,",
        " document,",
        " animation,",
        " sticker,",
        " gif,",
    )

    if any(marker in low for marker in normal_media_markers):
        return False

    return True


def special_telegram_giveaway_source_visible(
    window,
    chat_area: Rect,
    source_name: str,
) -> bool:
    """V27 backup detection after source transition, before source probing."""
    source_low = normalized_text(source_name).casefold()

    for item in control_items(window):
        rect = item["rect"]
        if not rect.intersects(chat_area):
            continue

        text = normalized_text(item.get("text", ""))
        low = text.casefold()

        if "giveaway prizes" not in low:
            continue

        # Strongest case: source identity itself is the service-card identity.
        name_match = source_low.endswith("giveaway prizes")

        service_hits = sum(
            token in low
            for token in (
                "received",
                "views",
                "reactions",
                "winners",
                "participants",
                "giveaway prizes",
            )
        )

        normal_media = any(
            marker in low
            for marker in (
                " photo,",
                " video,",
                " video message,",
                " document,",
                " animation,",
                " sticker,",
                " gif,",
            )
        )

        if (
            not normal_media
            and service_hits >= 3
            and (name_match or len(text) <= 700)
        ):
            log(
                "SPECIAL GIVEAWAY DETECTED V27 "
                "method='source-uia-backup' "
                f"source_name={source_name!r} "
                f"text={text[:220]!r}"
            )
            return True

    return False


def source_inaccessible_uia_visible(window) -> bool:
    """V28 fast read-only detector for the short Telegram toast."""
    for item in control_items(window):
        text = normalized_text(item.get("text", ""))
        low = text.casefold()
        if any(phrase in low for phrase in SOURCE_INACCESSIBLE_PHRASES):
            rect = item["rect"]
            log(
                "SOURCE INACCESSIBLE UIA V28 "
                f"text={text!r} "
                f"rect={rect.left},{rect.top},{rect.right},{rect.bottom}"
            )
            return True
    return False


def source_inaccessible_visual_visible(
    window,
    settings: dict[str, Any],
) -> bool:
    """V28 visual fallback for cases where the toast is not exposed by UIA."""
    try:
        template = load_unicode_gray_image(
            settings["source_inaccessible_template_path"]
        )
        gray, window_rect = screenshot_gray_and_rect(window)
    except RecoverableScannerUncertainError:
        raise
    except Exception as exception:
        log(
            "SOURCE INACCESSIBLE VISUAL V28 "
            f"load_error={exception!r}"
        )
        return False

    # Toast appears inside the central Telegram content area. Search broadly,
    # but avoid requiring an exact fixed coordinate.
    margin_x = int(window_rect.width * 0.16)
    margin_y = int(window_rect.height * 0.12)
    area = Rect(
        window_rect.left + margin_x,
        window_rect.top + margin_y,
        window_rect.right - margin_x,
        window_rect.bottom - margin_y,
    )

    roi = gray[
        area.top - window_rect.top: area.bottom - window_rect.top,
        area.left - window_rect.left: area.right - window_rect.left,
    ]

    if roi.size == 0:
        return False

    best_score = 0.0
    best_scale = 1.0
    best_xy = (0, 0)
    best_size = (0, 0)

    scale = settings["source_inaccessible_min_scale"]
    max_scale = settings["source_inaccessible_max_scale"]
    step = max(0.01, settings["source_inaccessible_scale_step"])

    while scale <= max_scale + 1e-9:
        width = max(30, int(round(template.shape[1] * scale)))
        height = max(12, int(round(template.shape[0] * scale)))

        if width <= roi.shape[1] and height <= roi.shape[0]:
            resized = cv2.resize(
                template,
                (width, height),
                interpolation=(
                    cv2.INTER_AREA
                    if scale < 1.0
                    else cv2.INTER_CUBIC
                ),
            )
            result = cv2.matchTemplate(
                roi,
                resized,
                cv2.TM_CCOEFF_NORMED,
            )
            _min_v, max_v, _min_l, max_l = cv2.minMaxLoc(result)
            if float(max_v) > best_score:
                best_score = float(max_v)
                best_scale = float(scale)
                best_xy = max_l
                best_size = (width, height)

        scale += step

    if best_score < settings["source_inaccessible_threshold"]:
        return False

    box = Rect(
        area.left + best_xy[0],
        area.top + best_xy[1],
        area.left + best_xy[0] + best_size[0],
        area.top + best_xy[1] + best_size[1],
    )
    log(
        "SOURCE INACCESSIBLE VISUAL V28 "
        f"score={best_score:.4f} "
        f"scale={best_scale:.2f} "
        f"box={box.left},{box.top},{box.right},{box.bottom}"
    )
    return True


def raise_if_source_inaccessible(
    window,
    settings: dict[str, Any],
    *,
    source_name: str,
    click_point: tuple[int, int] | None,
    stage: str,
    visual_fallback: bool,
) -> None:
    visible = source_inaccessible_uia_visible(window)

    if not visible and visual_fallback:
        visible = source_inaccessible_visual_visible(window, settings)

    if not visible:
        return

    point_text = (
        "none"
        if click_point is None
        else f"{click_point[0]},{click_point[1]}"
    )

    log(
        "SOURCE INACCESSIBLE DETECTED V28 "
        f"stage={stage!r} "
        f"source_name={source_name!r} "
        f"click={point_text}"
    )

    raise SourceInaccessibleError(
        "Sorry, this channel is not accessible."
    )


def wait_for_source_transition(
    window,
    chat_area: Rect,
    before_signature: tuple[str, ...],
    source_name: str,
    settings: dict[str, Any],
    click_point: tuple[int, int] | None = None,
) -> bool:
    # V33 CRITICAL ORDER:
    #
    # click happened immediately before this function;
    # BEFORE ANY UIA tree scan, capture a fast CENTER screenshot burst and
    # analyze the buffered frames for the two short Telegram toasts.
    watch_transient_source_toasts_v33(
        window,
        settings,
        source_name=source_name,
        click_point=click_point,
    )

    # Only now start the heavier transition/UIA work.
    deadline = (
        time.time()
        + settings[
            "source_transition_timeout"
        ]
    )

    poll_count = 0

    while (
        time.time()
        < deadline
    ):
        poll_count += 1

        # V29/V28 remain as backup detectors after the V33 center-burst window.
        raise_if_hidden_source_v29(
            window,
            settings,
            source_name=source_name,
            click_point=click_point,
            stage="source-transition-after-v33",
            visual_fallback=False,
        )

        raise_if_source_inaccessible(
            window,
            settings,
            source_name=source_name,
            click_point=click_point,
            stage="source-transition-after-v33",
            visual_fallback=False,
        )

        raise_if_no_chat_selected(
            window,
            settings,
            stage="source-transition-after-v33",
            visual_fallback=False,
        )

        after = header_signature(
            window,
            chat_area,
        )

        if source_name_visible_in_header(
            source_name,
            after,
        ):
            log(
                "SOURCE TRANSITION V30 "
                "verified_by=source_name_in_header "
                f"header={after!r}"
            )

            log(
                "SOURCE TRANSITION V23 "
                "verified_by=source_name_in_header "
                f"header={after!r}"
            )

            log(
                "SOURCE TRANSITION V14 "
                "verified_by=source_name_in_header "
                f"header={after!r}"
            )

            return True

        changed = (
            after
            != before_signature
        )

        meaningful = any(
            (
                len(
                    normalized_text(
                        value
                    )
                )
                >= 60
                or " received " in (
                    " "
                    + normalized_text(
                        value
                    ).casefold()
                    + " "
                )
                or " views" in normalized_text(
                    value
                ).casefold()
                or " photo" in (
                    " "
                    + normalized_text(
                        value
                    ).casefold()
                )
                or " video" in (
                    " "
                    + normalized_text(
                        value
                    ).casefold()
                )
            )
            for value in after
        )

        if (
            changed
            and meaningful
        ):
            log(
                "SOURCE TRANSITION V30 "
                "verified_by=meaningful_header_change "
                f"before={before_signature!r} "
                f"after={after!r}"
            )

            log(
                "SOURCE TRANSITION V23 "
                "verified_by=meaningful_header_change "
                f"before={before_signature!r} "
                f"after={after!r}"
            )

            log(
                "SOURCE TRANSITION V14 "
                "verified_by=meaningful_header_change "
                f"before={before_signature!r} "
                f"after={after!r}"
            )

            return True

        # Backup visual checks after a failed heavy transition test.
        if (
            poll_count == 1
            or (
                poll_count
                % settings[
                    "hidden_source_fast_visual_every"
                ]
                == 0
            )
        ):
            raise_if_hidden_source_v29(
                window,
                settings,
                source_name=source_name,
                click_point=click_point,
                stage="source-transition-backup-v33",
                visual_fallback=True,
            )

        if (
            poll_count == 1
            or (
                poll_count
                % settings[
                    "source_inaccessible_visual_every"
                ]
                == 0
            )
        ):
            raise_if_source_inaccessible(
                window,
                settings,
                source_name=source_name,
                click_point=click_point,
                stage="source-transition-backup-v33",
                visual_fallback=True,
            )

        if (
            poll_count == 1
            or poll_count % 3 == 0
        ):
            raise_if_no_chat_selected(
                window,
                settings,
                stage="source-transition-backup-v33",
                visual_fallback=True,
            )

        if (
            click_point is not None
            and poll_count % 4 == 0
            and hidden_source_visible(
                window,
                click_point,
                settings,
            )
        ):
            log(
                "HIDDEN SOURCE DETECTED V22 "
                f"source_name={source_name!r} "
                f"click="
                f"{click_point[0]},"
                f"{click_point[1]}"
            )

            raise HiddenSourceError(
                "The account was hidden by the user."
            )

        time.sleep(
            0.08
        )

    return False

def click_point_and_verify_source_transition(
    window,
    point: tuple[int, int],
    chat_area: Rect,
    before_signature: tuple[str, ...],
    source_name: str,
    settings: dict[str, Any],
    method: str,
) -> bool:
    x, y = point

    log(
        "FORWARD ICON CLICK V14 "
        f"method={method} "
        f"point={x},{y} "
        f"source_name={source_name!r}"
    )

    mouse_click(
        button="left",
        coords=(
            x,
            y,
        ),
    )

    return wait_for_source_transition(
        window,
        chat_area,
        before_signature,
        source_name,
        settings,
        click_point=point,
    )

def load_forwarded_template(
    settings: dict[str, Any],
) -> np.ndarray:
    """
    V18: Unicode-safe PNG loading for Windows paths with Cyrillic folders.
    Read bytes with numpy and decode them with OpenCV.
    """
    path = settings[
        "forward_template_path"
    ]

    if not path.exists():
        raise RuntimeError(
            "Не найден шаблон Forwarded from: "
            + str(path)
        )

    try:
        raw = np.fromfile(
            str(path),
            dtype=np.uint8,
        )
    except Exception as exception:
        raise RuntimeError(
            "Не удалось прочитать байты шаблона Forwarded from: "
            + str(path)
            + " | "
            + repr(exception)
        ) from exception

    if raw.size == 0:
        raise RuntimeError(
            "Шаблон Forwarded from пустой: "
            + str(path)
        )

    try:
        template = cv2.imdecode(
            raw,
            cv2.IMREAD_GRAYSCALE,
        )
    except Exception as exception:
        raise RuntimeError(
            "Не удалось декодировать шаблон Forwarded from: "
            + str(path)
            + " | "
            + repr(exception)
        ) from exception

    if template is None:
        raise RuntimeError(
            "Не удалось декодировать шаблон Forwarded from: "
            + str(path)
        )

    log(
        "FORWARD TEMPLATE LOAD V18 "
        f"path={str(path)!r} "
        f"bytes={raw.size} "
        f"shape={template.shape}"
    )

    return template

def screenshot_gray_and_rect(
    window,
) -> tuple[
    np.ndarray,
    Rect,
]:
    window_rect = rect_of(
        window
    )

    if window_rect is None:
        raise RuntimeError(
            "Не удалось определить rect окна для visual match."
        )

    image = capture_with_screen_grab_retry(
        lambda: window.capture_as_image()
    ).convert("RGB")

    array = np.array(
        image
    )

    gray = cv2.cvtColor(
        array,
        cv2.COLOR_RGB2GRAY,
    )

    return (
        gray,
        window_rect,
    )


def forward_item_fingerprint(
    item: dict[str, Any],
) -> str:
    value = normalized_text(
        item.get(
            "text",
            "",
        )
    ).casefold()

    return value[:420]


def same_forward_item_score(
    candidate: dict[str, Any],
    source_name: str,
    fingerprint: str,
) -> float:
    candidate_name = (
        source_name_from_forwarded(
            candidate.get(
                "text",
                "",
            )
        )
    )

    if (
        normalized_compare_text(
            candidate_name
        )
        != normalized_compare_text(
            source_name
        )
    ):
        return -1.0

    candidate_fingerprint = (
        forward_item_fingerprint(
            candidate
        )
    )

    if (
        not fingerprint
        or not candidate_fingerprint
    ):
        return 0.0

    return SequenceMatcher(
        None,
        fingerprint,
        candidate_fingerprint,
    ).ratio()


def all_forwarded_items(
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    return [
        item
        for item in items
        if (
            item.get("text")
            and contains_forwarded(
                item["text"]
            )
        )
    ]


def find_locked_forward_item(
    window,
    source_name: str,
    fingerprint: str,
) -> tuple[
    dict[str, Any] | None,
    float,
    list[dict[str, Any]],
]:
    items = control_items(
        window,
        stage='source-relocate-forwarded',
        budget_seconds=SOURCE_UIA_READ_BUDGET_SECONDS_V56,
    )

    ranked = []

    for candidate in all_forwarded_items(
        items
    ):
        score = same_forward_item_score(
            candidate,
            source_name,
            fingerprint,
        )

        if score < 0:
            continue

        ranked.append(
            (
                score,
                candidate,
            )
        )

    if not ranked:
        return (
            None,
            -1.0,
            items,
        )

    ranked.sort(
        key=lambda row: (
            -row[0],
            row[1]["rect"].width
            * row[1]["rect"].height,
        )
    )

    return (
        ranked[0][1],
        ranked[0][0],
        items,
    )


def windows_mouse_wheel(
    x: int,
    y: int,
    notches: int,
) -> None:
    """
    Positive notches = wheel UP in Telegram.
    """
    user32 = ctypes.windll.user32

    user32.SetCursorPos(
        int(x),
        int(y),
    )

    user32.mouse_event(
        0x0800,
        0,
        0,
        int(notches) * 120,
        0,
    )


def ensure_locked_forward_anchor_visible(
    window,
    chat_area: Rect,
    block: dict[str, Any],
    forwarded_item: dict[str, Any],
    settings: dict[str, Any],
) -> tuple[
    Rect,
    dict[str, Any],
    dict[str, Any],
]:
    """
    Lock the exact target forwarded message before scrolling.

    A huge message can cross targetY while its Forwarded-from header is
    hundreds of pixels above the viewport. We scroll THAT SAME message back
    into view, identified by source + beginning of message text.
    """
    if not settings[
        "forward_recenter_enabled"
    ]:
        return (
            chat_area,
            block,
            forwarded_item,
        )

    source_name = (
        source_name_from_forwarded(
            forwarded_item[
                "text"
            ]
        )
    )

    fingerprint = (
        forward_item_fingerprint(
            forwarded_item
        )
    )

    current_item = forwarded_item
    current_chat = chat_area

    margin = settings[
        "forward_recenter_visible_margin"
    ]

    minimum_score = settings[
        "forward_recenter_fingerprint_min_score"
    ]

    def visible() -> bool:
        anchor_top = (
            current_item[
                "rect"
            ].top
        )

        return (
            current_chat.top
            + margin
            <= anchor_top
            <= current_chat.bottom
            - margin
        )

    if visible():
        return (
            current_chat,
            block,
            current_item,
        )

    log(
        "FORWARD OFFSCREEN V22 "
        f"source={source_name!r} "
        f"anchorTop={current_item['rect'].top} "
        f"chat={current_chat.top}-{current_chat.bottom}"
    )

    # If anchor is above viewport, wheel UP moves old content downward.
    direction = (
        1
        if current_item[
            "rect"
        ].top
        < current_chat.top
        else -1
    )

    for step in range(
        1,
        settings[
            "forward_recenter_max_steps"
        ]
        + 1,
    ):
        wheel = (
            direction
            * settings[
                "forward_recenter_wheel_notches"
            ]
        )

        windows_mouse_wheel(
            current_chat.cx,
            current_chat.cy,
            wheel,
        )

        time.sleep(
            settings[
                "forward_recenter_settle"
            ]
        )

        candidate, score, items = (
            find_locked_forward_item(
                window,
                source_name,
                fingerprint,
            )
        )

        try:
            current_chat = (
                detect_chat_area(
                    window,
                    settings,
                    items,
                )
            )
        except Exception:
            pass

        if candidate is None:
            log(
                "FORWARD RECENTER V22 "
                f"step={step} "
                f"wheel={wheel} "
                "locked_item=not_found"
            )
            continue

        if score < minimum_score:
            log(
                "FORWARD RECENTER V22 "
                f"step={step} "
                f"wheel={wheel} "
                f"score={score:.3f} "
                f"minimum={minimum_score:.3f} "
                "accepted=False"
            )
            continue

        current_item = candidate

        log(
            "FORWARD RECENTER V22 "
            f"step={step} "
            f"wheel={wheel} "
            f"anchorTop={current_item['rect'].top} "
            f"score={score:.3f} "
            f"chat={current_chat.top}-{current_chat.bottom}"
        )

        if visible():
            old_rect = block[
                "rect"
            ]

            refreshed_block = dict(
                block
            )

            # V20 uses this mainly as a horizontal corridor.
            refreshed_block[
                "rect"
            ] = Rect(
                old_rect.left,
                current_chat.top,
                old_rect.right,
                current_chat.bottom,
            )

            log(
                "FORWARD RECENTER SUCCESS V22 "
                f"step={step} "
                f"anchorTop={current_item['rect'].top} "
                f"source={source_name!r}"
            )

            return (
                current_chat,
                refreshed_block,
                current_item,
            )

        # Gentle correction if a small wheel step overshot the viewport.
        if (
            direction > 0
            and current_item[
                "rect"
            ].top
            > current_chat.bottom
            - margin
        ):
            direction = -1

        elif (
            direction < 0
            and current_item[
                "rect"
            ].top
            < current_chat.top
            + margin
        ):
            direction = 1

    raise RuntimeError(
        "Forwarded from целевого большого сообщения находится вне экрана "
        "и не удалось безопасно вернуть именно этот anchor в chat area "
        f"за {settings['forward_recenter_max_steps']} шагов."
    )


def visual_forwarded_from_box(
    window,
    chat_area: Rect,
    forwarded_item: dict[str, Any],
    settings: dict[str, Any],
    target_block: dict[str, Any] | None = None,
) -> tuple[
    Rect,
    float,
    float,
]:
    """
    V20.

    Find the ACTUALLY RENDERED "Forwarded from" phrase.

    Important observation:
    UIA anchor.top can describe the top of the message container, not the
    actual text row. If Telegram draws an author/date row above Forwarded
    from, the phrase can be 50-100+ pixels lower.

    Therefore we keep the confidence threshold high, but search a larger
    vertical slice INSIDE the chosen target message.
    """
    template = load_forwarded_template(
        settings
    )

    gray, window_rect = (
        screenshot_gray_and_rect(
            window
        )
    )

    anchor = forwarded_item[
        "rect"
    ]

    block_rect = None

    if (
        isinstance(
            target_block,
            dict,
        )
        and isinstance(
            target_block.get("rect"),
            Rect,
        )
    ):
        block_rect = target_block[
            "rect"
        ]

    search_top = max(
        chat_area.top,
        anchor.top
        - settings[
            "forward_template_search_above"
        ],
    )

    search_bottom = min(
        chat_area.bottom,
        anchor.top
        + settings[
            "forward_template_search_below"
        ],
    )

    # Prefer the horizontal span of the already selected target message.
    # This prevents matching a Forwarded-from row in an unrelated neighbor.
    if block_rect is not None:
        search_left = max(
            chat_area.left,
            block_rect.left - 30,
        )
        search_right = min(
            chat_area.right,
            block_rect.right + 10,
        )
    else:
        search_left = chat_area.left
        search_right = chat_area.right

    local_left = max(
        0,
        search_left
        - window_rect.left,
    )
    local_top = max(
        0,
        search_top
        - window_rect.top,
    )
    local_right = min(
        gray.shape[1],
        search_right
        - window_rect.left,
    )
    local_bottom = min(
        gray.shape[0],
        search_bottom
        - window_rect.top,
    )

    roi = gray[
        local_top:local_bottom,
        local_left:local_right,
    ]

    if (
        roi.size == 0
        or roi.shape[0] < 8
        or roi.shape[1] < 30
    ):
        raise RuntimeError(
            "Слишком маленькая зона поиска Forwarded from."
        )

    log(
        "FORWARD VISUAL SEARCH V20 "
        f"anchorY={anchor.top} "
        f"area={search_left},{search_top},"
        f"{search_right},{search_bottom} "
        f"roi={roi.shape[1]}x{roi.shape[0]}"
    )

    minimum = max(
        0.40,
        settings[
            "forward_template_min_scale"
        ],
    )

    maximum = max(
        minimum,
        settings[
            "forward_template_max_scale"
        ],
    )

    step = max(
        0.01,
        settings[
            "forward_template_scale_step"
        ],
    )

    best = None
    scale = minimum

    while scale <= maximum + 1e-9:
        width = max(
            8,
            int(
                round(
                    template.shape[1]
                    * scale
                )
            ),
        )

        height = max(
            5,
            int(
                round(
                    template.shape[0]
                    * scale
                )
            ),
        )

        if (
            width > roi.shape[1]
            or height > roi.shape[0]
        ):
            scale += step
            continue

        resized = cv2.resize(
            template,
            (
                width,
                height,
            ),
            interpolation=(
                cv2.INTER_AREA
                if scale < 1.0
                else cv2.INTER_CUBIC
            ),
        )

        result = cv2.matchTemplate(
            roi,
            resized,
            cv2.TM_CCOEFF_NORMED,
        )

        (
            _minimum_value,
            maximum_value,
            _minimum_location,
            maximum_location,
        ) = cv2.minMaxLoc(
            result
        )

        x, y = maximum_location

        absolute_top = (
            window_rect.top
            + local_top
            + y
        )

        # UIA anchor is only a rough vertical guide. In V20 the penalty is
        # deliberately weaker because author/date rows can push the rendered
        # Forwarded-from phrase significantly lower.
        y_penalty = (
            abs(
                absolute_top
                - anchor.top
            )
            * 0.00045
        )

        effective = (
            float(maximum_value)
            - y_penalty
        )

        candidate = {
            "effective": effective,
            "score": float(
                maximum_value
            ),
            "scale": scale,
            "x": x,
            "y": y,
            "width": width,
            "height": height,
            "absolute_top": (
                absolute_top
            ),
        }

        if (
            best is None
            or candidate["effective"]
            > best["effective"]
        ):
            best = candidate

        scale += step

    if best is None:
        raise RuntimeError(
            "Visual match Forwarded from не дал кандидатов."
        )

    threshold = settings[
        "forward_template_threshold"
    ]

    log(
        "FORWARD VISUAL CANDIDATE V20 "
        f"score={best['score']:.4f} "
        f"effective={best['effective']:.4f} "
        f"scale={best['scale']:.2f} "
        f"top={best['absolute_top']} "
        f"anchorY={anchor.top} "
        f"deltaY={best['absolute_top'] - anchor.top}"
    )

    if best["score"] < threshold:
        raise RuntimeError(
            "Forwarded from визуально найден слишком неуверенно: "
            f"score={best['score']:.3f}, threshold={threshold:.3f}."
        )

    anchor_delta = abs(
        best[
            "absolute_top"
        ]
        - anchor.top
    )

    maximum_anchor_delta = settings[
        "forward_visual_max_anchor_delta"
    ]

    if anchor_delta > maximum_anchor_delta:
        log(
            "FORWARD VISUAL REJECT V22 "
            f"visualTop={best['absolute_top']} "
            f"anchorTop={anchor.top} "
            f"delta={anchor_delta} "
            f"max={maximum_anchor_delta} "
            f"score={best['score']:.4f}"
        )

        raise RuntimeError(
            "Visual Forwarded from найден у другого/слишком далёкого "
            "anchor: "
            f"deltaY={anchor_delta}px, "
            f"max={maximum_anchor_delta}px."
        )

    left = (
        window_rect.left
        + local_left
        + best["x"]
    )

    top = (
        window_rect.top
        + local_top
        + best["y"]
    )

    box = Rect(
        int(left),
        int(top),
        int(
            left
            + best["width"]
        ),
        int(
            top
            + best["height"]
        ),
    )

    log(
        "FORWARD VISUAL MATCH V20 "
        f"score={best['score']:.4f} "
        f"scale={best['scale']:.2f} "
        f"box="
        f"{box.left},"
        f"{box.top},"
        f"{box.right},"
        f"{box.bottom} "
        f"rightX={box.right}"
    )

    # Keep the old marker as well for compatibility with existing log checks.
    log(
        "FORWARD VISUAL MATCH V15 "
        f"score={best['score']:.4f} "
        f"scale={best['scale']:.2f} "
        f"box="
        f"{box.left},"
        f"{box.top},"
        f"{box.right},"
        f"{box.bottom} "
        f"rightX={box.right}"
    )

    return (
        box,
        best["score"],
        best["scale"],
    )

def visual_icon_click_points(
    phrase_box: Rect,
    settings: dict[str, Any],
) -> list[
    tuple[
        tuple[int, int],
        str,
    ]
]:
    """
    Base X comes from the true rendered right edge of the 'm' in 'from'.
    Only a tiny offset to the avatar center remains configurable.
    """
    base_x = (
        phrase_box.right
        + settings[
            "forward_icon_after_text"
        ]
    )

    base_y = (
        phrase_box.cy
    )

    points = [
        (
            (
                base_x,
                base_y,
            ),
            "visual-right-edge",
        )
    ]

    step = max(
        1,
        settings[
            "forward_icon_visual_retry_step"
        ],
    )

    count = max(
        0,
        settings[
            "forward_icon_visual_retry_count"
        ],
    )

    for number in range(
        1,
        count + 1,
    ):
        for delta in (
            number * step,
            -number * step,
        ):
            points.append(
                (
                    (
                        base_x
                        + delta,
                        base_y,
                    ),
                    (
                        "visual-right-edge"
                        f"{delta:+d}px"
                    ),
                )
            )

    return points


def source_v60_capture_forward_fingerprint(window, phrase_box: Rect) -> None:
    """Keep a volatile screenshot crop; never persist personal chat imagery."""
    global _SOURCE_V60_FORWARD_IMAGE
    _SOURCE_V60_FORWARD_IMAGE = None
    try:
        rgb, wr = screenshot_rgb_and_rect_v40(window)
        # The forwarded content begins directly below its "Forwarded from"
        # label. Keep the media and beginning of the caption, not the sidebar.
        x1 = max(0, phrase_box.left - wr.left - 16)
        x2 = min(rgb.shape[1], x1 + 440)
        y1 = max(0, phrase_box.bottom - wr.top + 5)
        y2 = min(rgb.shape[0] - 100, y1 + 660)
        if x2 - x1 < 230 or y2 - y1 < 160:
            log("SOURCE FINGERPRINT V60 unavailable reason='small_crop'")
            return
        _SOURCE_V60_FORWARD_IMAGE = rgb[y1:y2, x1:x2].copy()
        log(f"SOURCE FINGERPRINT V60 captured size={x2-x1}x{y2-y1}")
    except Exception as exc:
        log(f"SOURCE FINGERPRINT V60 unavailable error={exc!r}")


def source_v60_image_match_scores(
    fingerprint: np.ndarray, rgb: np.ndarray, wr: Rect,
    regions: list[Rect],
) -> list[tuple[int, float]]:
    """ORB + RANSAC verifies shared picture content despite crops/resizing."""
    detector = cv2.ORB_create(nfeatures=1100, fastThreshold=13)
    fg = cv2.cvtColor(fingerprint, cv2.COLOR_RGB2GRAY)
    kp_f, des_f = detector.detectAndCompute(fg, None)
    if des_f is None or len(kp_f) < 25:
        return []
    matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
    result: list[tuple[int, float]] = []
    for idx, rect in enumerate(regions):
        part = rgb[max(0, rect.top-wr.top):min(rgb.shape[0],rect.bottom-wr.top),
                   max(0,rect.left-wr.left):min(rgb.shape[1],rect.right-wr.left)]
        if part.size == 0:
            continue
        kp_c, des_c = detector.detectAndCompute(cv2.cvtColor(part,cv2.COLOR_RGB2GRAY),None)
        if des_c is None or len(kp_c) < 15:
            continue
        pairs = matcher.knnMatch(des_f,des_c,k=2)
        good = [m for pair in pairs if len(pair)==2 for m,n in [pair] if m.distance < 0.72*n.distance]
        if len(good) < 14:
            continue
        a = np.float32([kp_f[m.queryIdx].pt for m in good]).reshape(-1,1,2)
        b = np.float32([kp_c[m.trainIdx].pt for m in good]).reshape(-1,1,2)
        h, mask = cv2.findHomography(a,b,cv2.RANSAC,4.0)
        inliers = int(mask.sum()) if h is not None and mask is not None else 0
        if inliers >= 12 and inliers/len(good) >= 0.52:
            result.append((idx,float(inliers)))
    return sorted(result,key=lambda v:v[1],reverse=True)




def source_v61_partial_media_scores(
    fingerprint: np.ndarray, rgb: np.ndarray, wr: Rect, regions: list[Rect],
) -> list[tuple[int, float]]:
    """Match individual media portions, not whole Telegram message envelopes.

    ORB/RANSAC handles image resizing and clipped captions. Require enough
    geometric inliers; a repeated generic word alone cannot pass this test.
    """
    if fingerprint is None or not regions:
        return []
    h, w = fingerprint.shape[:2]
    if h < 120 or w < 200:
        return []
    # The forwarded snapshot can contain the photo plus a changing caption.
    # Separate upper/lower media to survive edits, scroll clipping and layout.
    samples = [fingerprint]
    if h >= 300:
        samples.extend((fingerprint[:int(h * 0.65)],
                        fingerprint[int(h * 0.18):int(h * 0.88)]))
    best: dict[int, float] = {}
    for sample in samples:
        for idx, score in source_v60_image_match_scores(sample, rgb, wr, regions):
            best[idx] = max(score, best.get(idx, 0.0))
    return sorted(best.items(), key=lambda v: v[1], reverse=True)


def source_v61_accept_unique_photo(ranking: list[tuple[int, float]]) -> int | None:
    """Choose only a strong and well separated local image match."""
    if not ranking:
        return None
    best_id, score = ranking[0]
    second = ranking[1][1] if len(ranking) > 1 else 0.0
    if score >= 20 and (second == 0 or score >= second * 1.75 and score - second >= 8):
        return best_id
    return None


def source_v62_direct_media_match(
    fingerprint: np.ndarray, rgb: np.ndarray, wr: Rect, chat_area: Rect,
) -> Rect | None:
    """Find shared media directly in the chat pixels, without a white bubble.

    Use RANSAC inlier geometry, reject weak/degenerate matches and never
    extrapolate a complete Telegram bubble from a media hit alone.
    """
    if fingerprint is None:
        return None
    # Screen-coordinate chat viewport is essential: never match sidebar,
    # header, pinned controls or footer when searching for a source post.
    x1 = max(0, chat_area.left - wr.left + 12)
    x2 = min(rgb.shape[1], chat_area.right - wr.left - 12)
    y1 = max(0, chat_area.top - wr.top + 96)
    y2 = min(rgb.shape[0], chat_area.bottom - wr.top - 72)
    if x2 - x1 < 230 or y2 - y1 < 180:
        log('SOURCE DIRECT MEDIA V62 unavailable reason=small_chat_viewport')
        return None
    target = rgb[y1:y2, x1:x2, :3]
    gray_target = cv2.cvtColor(target, cv2.COLOR_RGB2GRAY)
    orb = cv2.ORB_create(nfeatures=1700, fastThreshold=11)
    kp_target, des_target = orb.detectAndCompute(gray_target, None)
    if des_target is None or len(kp_target) < 30:
        log('SOURCE DIRECT MEDIA V62 unavailable reason=no_target_features')
        return None
    matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
    h, w = fingerprint.shape[:2]
    samples = [fingerprint]
    if h >= 310:
        samples.extend((fingerprint[:int(h * 0.70)],
                        fingerprint[int(h * 0.10):int(h * 0.85)]))
    found = []
    for sample_id, sample in enumerate(samples):
        if min(sample.shape[:2]) < 120:
            continue
        kp_f, des_f = orb.detectAndCompute(cv2.cvtColor(sample, cv2.COLOR_RGB2GRAY), None)
        if des_f is None or len(kp_f) < 30:
            continue
        good = []
        for pair in matcher.knnMatch(des_f, des_target, k=2):
            if len(pair) == 2 and pair[0].distance < 0.68 * pair[1].distance:
                good.append(pair[0])
        if len(good) < 24:
            continue
        p1 = np.float32([kp_f[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
        p2 = np.float32([kp_target[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
        H, mask = cv2.findHomography(p1, p2, cv2.RANSAC, 3.5)
        if H is None or mask is None:
            continue
        matched = p2[mask.ravel().astype(bool)].reshape(-1, 2)
        inliers = len(matched)
        if inliers < 20 or inliers / len(good) < 0.55:
            continue
        mx, my, mw, mh = cv2.boundingRect(matched.astype(np.float32))
        # Narrow clustered matches cannot establish a safe message region.
        if mw < 155 or mh < 100 or mw * mh < 22000:
            continue
        # Inliers must spread over a meaningful part of the source media.
        source_matched = p1[mask.ravel().astype(bool)].reshape(-1, 2)
        sx, sy, sw, sh = cv2.boundingRect(source_matched.astype(np.float32))
        if sw < 130 or sh < 90:
            continue
        # Only the visible match is verified. Pad conservatively to seek the
        # context menu inside the same media, not in adjacent messages.
        left = max(chat_area.left + 14, wr.left + x1 + mx - 12)
        top = max(chat_area.top + 96, wr.top + y1 + my - 14)
        right = min(chat_area.right - 14, wr.left + x1 + mx + mw + 12)
        bottom = min(chat_area.bottom - 72, wr.top + y1 + my + mh + 14)
        box = Rect(int(left), int(top), int(right), int(bottom))
        if box.width < 190 or box.height < 135:
            continue
        found.append((inliers, sample_id, box))
    found.sort(key=lambda item: item[0], reverse=True)
    log(f'SOURCE DIRECT MEDIA V62 matches={[(a,b,str(c)) for a,b,c in found[:4]]!r}')
    if not found:
        return None
    best_score, _, best_box = found[0]
    # Other sample variants of the SAME image can overlap, which is fine.
    # Distinct high-scoring locations are ambiguous and must not be clicked.
    for score, _, other in found[1:]:
        ix = max(0, min(best_box.right, other.right) - max(best_box.left, other.left))
        iy = max(0, min(best_box.bottom, other.bottom) - max(best_box.top, other.top))
        overlap = ix * iy / max(1, min(best_box.width*best_box.height, other.width*other.height))
        if overlap < 0.40 and score >= max(18, best_score * 0.50):
            log('SOURCE DIRECT MEDIA V62 ambiguous reason=distinct_matches')
            return None
    log(f'SOURCE DIRECT MEDIA V62 accepted inliers={best_score} rect={best_box!r}')
    return best_box


def source_v61_search_neighbors(window, chat_area: Rect) -> Rect | None:
    """At most two wheel steps each way around the Telegram transition.

    No speculative right clicks during discovery. The returned rectangle
    belongs to the *current* screenshot, so the caller may probe it safely.
    """
    if _SOURCE_V60_FORWARD_IMAGE is None:
        return None
    # Examine two screens above arrival, then descend through arrival to two
    # screens below it. Stops on first unique high-confidence image match.
    # The caller has already examined the arrival frame itself.
    movements = (2, 2, -2, -2, -2, -2)
    for step, wheel in enumerate(movements, 1):
        check_index_timeout()
        windows_mouse_wheel(chat_area.cx, chat_area.cy, wheel)
        sleep_with_index_timeout(0.45)
        rgb, wr = screenshot_rgb_and_rect_v40(window)
        # V62: match pixels directly before asking for white bubbles.
        direct = source_v62_direct_media_match(_SOURCE_V60_FORWARD_IMAGE, rgb, wr, chat_area)
        if direct is not None:
            log(f"SOURCE NEIGHBOR SEARCH V62 selected step={step} rect={direct!r}")
            return direct
        regions = source_v59_visual_candidates(rgb, wr)
        ranking = source_v61_partial_media_scores(
            _SOURCE_V60_FORWARD_IMAGE, rgb, wr, regions
        )
        log(f"SOURCE NEIGHBOR SEARCH V61 step={step}/{len(movements)} "
            f"wheel={wheel} candidates={len(regions)} ranking={ranking[:3]!r}")
        chosen = source_v61_accept_unique_photo(ranking)
        if chosen is not None:
            log(f"SOURCE NEIGHBOR SEARCH V61 selected step={step} "
                f"rect={regions[chosen]!r}")
            return regions[chosen]
    return None


def click_forward_anchor_source(
    forwarded_item: dict[str, Any],
    block: dict[str, Any],
    settings: dict[str, Any],
    window=None,
    chat_area: Rect | None = None,
) -> tuple[
    str,
    tuple[int, int],
]:
    source_name = (
        source_name_from_forwarded(
            forwarded_item[
                "text"
            ]
        )
    )

    if not source_name:
        raise RuntimeError(
            "Forwarded from найден, но название после from "
            "извлечь не удалось."
        )

    if (
        window is None
        or chat_area is None
    ):
        raise RuntimeError(
            "V22 требует window и chat_area."
        )

    (
        chat_area,
        block,
        forwarded_item,
    ) = ensure_locked_forward_anchor_visible(
        window,
        chat_area,
        block,
        forwarded_item,
        settings,
    )

    refreshed_name = (
        source_name_from_forwarded(
            forwarded_item[
                "text"
            ]
        )
    )

    if refreshed_name:
        source_name = refreshed_name

    # UNSUPPORTED MESSAGE SKIP V35: the locked item may have refreshed.
    if is_unsupported_ayugram_message(forwarded_item.get("text", "")):
        raise UnsupportedMessageError(
            "AyuGram unsupported placeholder in refreshed forwarded item"
        )

    before_signature = (
        header_signature(
            window,
            chat_area,
        )
    )

    phrase_box, score, scale = (
        visual_forwarded_from_box(
            window,
            chat_area,
            forwarded_item,
            settings,
            target_block=block,
        )
    )

    source_v60_capture_forward_fingerprint(window, phrase_box)

    tried = visual_icon_click_points(
        phrase_box,
        settings,
    )

    last_point = (
        phrase_box.right,
        phrase_box.cy,
    )

    for point, method in tried:
        last_point = point

        verified = (
            click_point_and_verify_source_transition(
                window,
                point,
                chat_area,
                before_signature,
                source_name,
                settings,
                method,
            )
        )

        if verified:
            log(
                "FORWARD CLICK V22 SUCCESS "
                f"method={method} "
                f"phraseRightX={phrase_box.right} "
                f"click={point[0]},{point[1]} "
                f"matchScore={score:.4f} "
                f"scale={scale:.2f} "
                f"source_name={source_name!r}"
            )

            log(
                "FORWARD CLICK V15 SUCCESS "
                f"method={method} "
                f"phraseRightX={phrase_box.right} "
                f"click={point[0]},{point[1]} "
                f"matchScore={score:.4f} "
                f"scale={scale:.2f} "
                f"source_name={source_name!r}"
            )

            return (
                source_name,
                point,
            )

    raise RuntimeError(
        "Forwarded from визуально найден, но клики справа от 'from' "
        "не открыли исходный Telegram-канал. "
        f"phraseRightX={phrase_box.right}; "
        f"последняя точка={last_point[0]},{last_point[1]}."
    )

def choose_forwarded_source(
    target: dict[str, Any],
    neighbours: list[
        dict[str, Any]
    ],
    chat_area: Rect,
) -> tuple[
    dict[str, Any],
    dict[str, Any],
]:
    search_blocks = [
        target,
        *neighbours,
    ]

    best = []

    for priority, block in enumerate(
        search_blocks
    ):
        for item in (
            forwarded_items_in_block(
                block
            )
        ):
            distance = abs(
                block["rect"].cy
                - chat_area.cy
            )

            best.append(
                (
                    priority,
                    distance,
                    item["rect"].top,
                    block,
                    item,
                )
            )

        # If target block has a Forwarded from, never jump elsewhere.
        if (
            priority == 0
            and best
        ):
            break

    if not best:
        raise RuntimeError(
            "В целевом сообщении и ближайших соседях "
            "не найден Forwarded from."
        )

    best.sort(
        key=lambda row: (
            row[0],
            row[1],
            row[2],
        )
    )

    _, _, _, block, item = (
        best[0]
    )

    return (
        block,
        item,
    )


def click_forwarded_source(
    forwarded_item: dict[str, Any],
    block: dict[str, Any],
    settings: dict[str, Any],
) -> tuple[str, tuple[int, int]]:
    parsed_name = (
        source_name_from_forwarded(
            forwarded_item["text"]
        )
    )

    source_name = (
        parsed_name
    )

    source_control = (
        find_source_link_control_near_forwarded(
            forwarded_item,
            block,
        )
    )

    if source_control is not None:
        candidate_name = (
            normalized_text(
                source_control["text"]
            )
        )

        candidate_low = (
            candidate_name.lower()
        )

        # UIA frequently exposes the clickable author as a generic
        # accessibility label such as "Sender". It may still be the
        # correct thing to click, but NEVER use that label as channel name.
        candidate_is_generic = (
            not candidate_name
            or candidate_low
            in GENERIC_SOURCE_LABELS
            or candidate_low.startswith(
                "sender "
            )
            or candidate_low.startswith(
                "author "
            )
        )

        if (
            not candidate_is_generic
            and not contains_forwarded(
                candidate_name
            )
            and len(
                candidate_name
            )
            <= 140
        ):
            source_name = (
                candidate_name
            )

        rect = source_control[
            "rect"
        ]

        click_x = rect.cx
        click_y = rect.cy

        try:
            source_control[
                "control"
            ].click_input()
        except Exception:
            mouse_click(
                button="left",
                coords=(
                    click_x,
                    click_y,
                ),
            )

        click_method = (
            "source-control"
        )

    else:
        rect = forwarded_item[
            "rect"
        ]

        click_x = max(
            rect.left + 6,
            rect.right
            - settings[
                "forward_right_inset"
            ],
        )
        click_y = rect.cy

        mouse_click(
            button="left",
            coords=(
                click_x,
                click_y,
            ),
        )

        click_method = (
            "forwarded-right-inset"
        )

    log(
        "FORWARDED V11 "
        f"method={click_method} "
        f"click={click_x},{click_y} "
        f"forwarded_text="
        f"{forwarded_item['text'][:180]!r} "
        f"parsed_name={parsed_name!r} "
        f"final_source_name="
        f"{source_name!r}"
    )

    if not source_name:
        raise RuntimeError(
            "Forwarded from найден, но из него не удалось "
            "получить реальное название исходного канала."
        )

    return (
        source_name,
        (
            click_x,
            click_y,
        ),
    )

def no_chat_selected_uia_visible(
    window,
) -> bool:
    items = control_items(
        window,
        stage='source-no-chat',
        budget_seconds=SOURCE_UIA_READ_BUDGET_SECONDS_V56,
    )

    for item in items:
        value = normalized_text(
            item.get(
                "text",
                "",
            )
        ).casefold()

        if not value:
            continue

        if any(
            phrase in value
            for phrase in NO_CHAT_SELECTED_PHRASES
        ):
            log(
                "NO CHAT UIA V23 "
                f"text={item['text']!r} "
                f"rect="
                f"{item['rect'].left},"
                f"{item['rect'].top},"
                f"{item['rect'].right},"
                f"{item['rect'].bottom}"
            )
            return True

    return False


def no_chat_selected_visual_match(
    window,
    settings: dict[str, Any],
) -> tuple[
    bool,
    float,
    Rect | None,
]:
    template = load_unicode_gray_image(
        settings[
            "no_chat_selected_template_path"
        ]
    )

    gray, window_rect = screenshot_gray_and_rect(
        window
    )

    center_x = window_rect.cx
    center_y = window_rect.cy

    radius_x = int(
        window_rect.width
        * settings[
            "no_chat_selected_radius_x_pct"
        ]
        / 100
    )

    radius_y = int(
        window_rect.height
        * settings[
            "no_chat_selected_radius_y_pct"
        ]
        / 100
    )

    area = Rect(
        max(
            window_rect.left,
            center_x - radius_x,
        ),
        max(
            window_rect.top,
            center_y - radius_y,
        ),
        min(
            window_rect.right,
            center_x + radius_x,
        ),
        min(
            window_rect.bottom,
            center_y + radius_y,
        ),
    )

    roi = gray[
        area.top - window_rect.top:
        area.bottom - window_rect.top,
        area.left - window_rect.left:
        area.right - window_rect.left,
    ]

    if (
        roi.size == 0
        or roi.shape[0] < 10
        or roi.shape[1] < 50
    ):
        return (
            False,
            0.0,
            None,
        )

    minimum = max(
        0.40,
        settings[
            "no_chat_selected_min_scale"
        ],
    )
    maximum = max(
        minimum,
        settings[
            "no_chat_selected_max_scale"
        ],
    )
    step = max(
        0.01,
        settings[
            "no_chat_selected_scale_step"
        ],
    )

    best = None
    scale = minimum

    while scale <= maximum + 1e-9:
        width = max(
            20,
            int(
                round(
                    template.shape[1]
                    * scale
                )
            ),
        )
        height = max(
            8,
            int(
                round(
                    template.shape[0]
                    * scale
                )
            ),
        )

        if (
            width > roi.shape[1]
            or height > roi.shape[0]
        ):
            scale += step
            continue

        resized = cv2.resize(
            template,
            (
                width,
                height,
            ),
            interpolation=(
                cv2.INTER_AREA
                if scale < 1.0
                else cv2.INTER_CUBIC
            ),
        )

        result = cv2.matchTemplate(
            roi,
            resized,
            cv2.TM_CCOEFF_NORMED,
        )

        (
            _min_value,
            max_value,
            _min_location,
            max_location,
        ) = cv2.minMaxLoc(
            result
        )

        candidate = {
            "score": float(
                max_value
            ),
            "scale": float(
                scale
            ),
            "x": int(
                max_location[0]
            ),
            "y": int(
                max_location[1]
            ),
            "width": width,
            "height": height,
        }

        if (
            best is None
            or candidate[
                "score"
            ]
            > best[
                "score"
            ]
        ):
            best = candidate

        scale += step

    if best is None:
        return (
            False,
            0.0,
            None,
        )

    box = Rect(
        area.left
        + best["x"],
        area.top
        + best["y"],
        area.left
        + best["x"]
        + best["width"],
        area.top
        + best["y"]
        + best["height"],
    )

    valid = (
        best[
            "score"
        ]
        >= settings[
            "no_chat_selected_threshold"
        ]
    )

    if valid:
        log(
            "NO CHAT VISUAL V23 "
            f"score={best['score']:.4f} "
            f"scale={best['scale']:.2f} "
            f"box="
            f"{box.left},"
            f"{box.top},"
            f"{box.right},"
            f"{box.bottom}"
        )

    return (
        valid,
        best["score"],
        box,
    )


def no_chat_selected_visible(
    window,
    settings: dict[str, Any],
    *,
    visual_fallback: bool = True,
) -> bool:
    if no_chat_selected_uia_visible(
        window
    ):
        return True

    if not visual_fallback:
        return False

    try:
        visible, _score, _box = (
            no_chat_selected_visual_match(
                window,
                settings,
            )
        )
        return visible
    except RecoverableScannerUncertainError:
        raise
    except Exception as exception:
        log(
            "NO CHAT DETECTOR V23 "
            f"visual_error={exception!r}"
        )
        return False


def raise_if_no_chat_selected(
    window,
    settings: dict[str, Any],
    *,
    stage: str,
    visual_fallback: bool = True,
) -> None:
    if no_chat_selected_visible(
        window,
        settings,
        visual_fallback=visual_fallback,
    ):
        log(
            "NO CHAT SELECTED V23 "
            f"stage={stage!r}"
        )

        raise NoChatSelectedError(
            "Select a chat to start messaging"
        )


def wait_for_missing_text(
    window,
    timeout: float,
) -> bool:
    deadline = time.time() + timeout

    while time.time() < deadline:
        check_index_timeout()
        items = control_items(window)

        joined = "\n".join(
            item["text"].lower()
            for item in items
            if item["text"]
        )

        if any(
            phrase in joined
            for phrase in MISSING_PHRASES
        ):
            return True

        time.sleep(0.2)

    return False


def clear_clipboard() -> str:
    sentinel = (
        "__GIVEAWAY_"
        + str(time.time_ns())
        + "__"
    )

    pyperclip.copy(
        sentinel
    )

    return sentinel


def visible_menu_items():
    result = []

    try:
        controls = Desktop(
            backend="uia"
        ).descendants(
            control_type="MenuItem"
        )
    except Exception:
        controls = []

    for control in controls:
        try:
            if not control.is_visible():
                continue

            text = normalized_text(
                control.window_text()
            )

            if text:
                result.append(
                    (
                        control,
                        text,
                    )
                )
        except Exception:
            pass

    return result


def click_menu_item(
    names: Iterable[str],
) -> bool:
    exact = tuple(
        normalized_text(name).lower()
        for name in names
    )

    for control, text in (
        visible_menu_items()
    ):
        low = text.lower()

        if low not in exact:
            continue

        try:
            control.click_input()
            return True
        except Exception:
            try:
                control.invoke()
                return True
            except Exception:
                pass

    return False


def dismiss_context_menu_safe(
    window,
    settings: dict[str, Any],
    fallback_point: tuple[int, int] | None = None,
) -> None:
    """
    V24 local dismiss.

    This helper must be called ONLY when we already proved that the Telegram
    context menu is open (the Copy Text + Copy Post Link icon pair was found).

    It never clicks a far-right gutter or another Telegram panel. Instead it
    left-clicks the SAME post point that opened the menu. This closes the
    popup while keeping the selected chat and source post stable.

    Failed probes with pair=None must NOT call this function at all.
    """
    if fallback_point is None:
        return

    try:
        mouse_click(
            button="left",
            coords=fallback_point,
        )
    except Exception as exception:
        log(
            "CONTEXT DISMISS V24 "
            f"point={fallback_point!r} "
            f"error={exception!r}"
        )
        return

    time.sleep(0.06)

def right_click_and_copy(
    point: tuple[int, int],
    settings: dict[str, Any],
    menu_names: Iterable[str],
) -> str:
    sentinel = clear_clipboard()

    mouse_click(
        button="right",
        coords=point,
    )

    time.sleep(
        settings["context_delay"]
    )

    if not click_menu_item(
        menu_names
    ):
        try:
            mouse_click(button="left", coords=point)
        except Exception:
            pass
        return ""

    time.sleep(0.30)

    value = pyperclip.paste()

    if (
        not isinstance(value, str)
        or value == sentinel
    ):
        return ""

    return value.strip()


def is_near_white(
    rgb: tuple[int, ...],
    minimum: int,
    spread: int,
) -> bool:
    if len(rgb) < 3:
        return False

    r, g, b = rgb[:3]

    return (
        min(r, g, b) >= minimum
        and max(r, g, b)
        - min(r, g, b)
        <= spread
    )


def point_in_any_rect(
    x: int,
    y: int,
    rects: Iterable[Rect],
) -> bool:
    return any(
        rect.contains_point(
            x,
            y,
        )
        for rect in rects
    )


def white_patch(
    image: Image.Image,
    x: int,
    y: int,
    *,
    radius: int,
    minimum: int,
    spread: int,
) -> bool:
    width, height = image.size

    if (
        x - radius < 0
        or y - radius < 0
        or x + radius >= width
        or y + radius >= height
    ):
        return False

    checks = (
        (0, 0),
        (-radius, 0),
        (radius, 0),
        (0, -radius),
        (0, radius),
        (-radius, -radius),
        (radius, radius),
    )

    return all(
        is_near_white(
            image.getpixel(
                (
                    x + dx,
                    y + dy,
                )
            ),
            minimum,
            spread,
        )
        for dx, dy in checks
    )


def menu_has_message_copy_action() -> bool:
    acceptable = {
        *(
            normalized_text(name).lower()
            for name in COPY_TEXT_MENU_NAMES
        ),
        *(
            normalized_text(name).lower()
            for name in COPY_POST_LINK_MENU_NAMES
        ),
    }

    for _control, text in (
        visible_menu_items()
    ):
        if normalized_text(
            text
        ).lower() in acceptable:
            return True

    return False


def verify_context_point(
    point: tuple[int, int],
    settings: dict[str, Any],
) -> bool:
    mouse_click(
        button="right",
        coords=point,
    )

    time.sleep(
        settings[
            "context_probe_delay"
        ]
    )

    valid = (
        menu_has_message_copy_action()
    )

    try:
        mouse_click(button="left", coords=point)
    except Exception:
        pass
    time.sleep(0.08)

    return valid


def uniform_patch_score(
    image: Image.Image,
    x: int,
    y: int,
    radius: int = 2,
) -> float:
    width, height = image.size

    if (
        x - radius < 0
        or y - radius < 0
        or x + radius >= width
        or y + radius >= height
    ):
        return 9999.0

    pixels = []

    for dy in range(
        -radius,
        radius + 1,
    ):
        for dx in range(
            -radius,
            radius + 1,
        ):
            pixel = image.getpixel(
                (
                    x + dx,
                    y + dy,
                )
            )

            if len(pixel) < 3:
                continue

            pixels.append(
                pixel[:3]
            )

    if not pixels:
        return 9999.0

    means = [
        sum(
            pixel[channel]
            for pixel in pixels
        )
        / len(pixels)
        for channel in range(3)
    ]

    variance = sum(
        (
            pixel[channel]
            - means[channel]
        ) ** 2
        for pixel in pixels
        for channel in range(3)
    ) / (
        len(pixels) * 3
    )

    return variance


def find_white_free_pixel(
    window,
    block: dict[str, Any],
    settings: dict[str, Any],
) -> tuple[int, int]:
    """
    White is preferred, as requested, but the final criterion is stronger:
    right-clicking the point must expose Copy Text / Copy Post Link.

    This prevents failure on media-heavy posts or slightly non-white themes.
    """
    window_rect = rect_of(
        window
    )

    if window_rect is None:
        raise RuntimeError(
            "Не удалось получить окно для screenshot."
        )

    image = capture_with_screen_grab_retry(
        lambda: window.capture_as_image()
    )

    block_rect = (
        block["rect"]
    )

    excluded = [
        item["rect"].expanded(4)
        for item in block["items"]
        if item[
            "rect"
        ].intersects(
            block_rect
        )
        and item["rect"].width
        < block_rect.width * 0.94
        and item["rect"].height
        < block_rect.height * 0.94
    ]

    margin = max(
        7,
        min(
            16,
            block_rect.height // 12,
        ),
    )

    search = Rect(
        block_rect.left + margin,
        block_rect.top + margin,
        block_rect.right - margin,
        block_rect.bottom - margin,
    )

    if (
        search.width <= 12
        or search.height <= 12
    ):
        raise RuntimeError(
            "Целевой блок слишком маленький для контекстного клика."
        )

    center_x = search.cx
    center_y = search.cy

    step = max(
        2,
        settings[
            "white_search_step"
        ],
    )

    white_candidates = []
    fallback_candidates = []

    for y in range(
        search.top,
        search.bottom,
        step,
    ):
        for x in range(
            search.left,
            search.right,
            step,
        ):
            if point_in_any_rect(
                x,
                y,
                excluded,
            ):
                continue

            local_x = (
                x
                - window_rect.left
            )
            local_y = (
                y
                - window_rect.top
            )

            if not (
                0 <= local_x
                < image.size[0]
                and 0 <= local_y
                < image.size[1]
            ):
                continue

            center_distance = (
                (x - center_x) ** 2
                + (
                    y - center_y
                ) ** 2
            )

            uniformity = (
                uniform_patch_score(
                    image,
                    local_x,
                    local_y,
                    radius=2,
                )
            )

            fallback_candidates.append(
                (
                    uniformity
                    + center_distance
                    * 0.0008,
                    x,
                    y,
                    False,
                )
            )

            if white_patch(
                image,
                local_x,
                local_y,
                radius=settings[
                    "white_patch_radius"
                ],
                minimum=settings[
                    "white_min"
                ],
                spread=settings[
                    "white_spread"
                ],
            ):
                white_candidates.append(
                    (
                        center_distance,
                        x,
                        y,
                        True,
                    )
                )

    white_candidates.sort(
        key=lambda row: row[0]
    )

    fallback_candidates.sort(
        key=lambda row: row[0]
    )

    # White points first, then uniform empty-looking points.
    combined = (
        white_candidates
        + [
            row
            for row in fallback_candidates
            if (
                row[1],
                row[2],
            )
            not in {
                (
                    white[1],
                    white[2],
                )
                for white in white_candidates
            }
        ]
    )

    limit = max(
        4,
        settings[
            "context_probe_candidates"
        ],
    )

    for rank, (
        score,
        x,
        y,
        is_white,
    ) in enumerate(
        combined[:limit],
        start=1,
    ):
        log(
            "CONTEXT PROBE "
            f"rank={rank} "
            f"point={x},{y} "
            f"white={is_white} "
            f"score={score:.2f}"
        )

        if verify_context_point(
            (
                x,
                y,
            ),
            settings,
        ):
            log(
                "CONTEXT POINT VERIFIED "
                f"{x},{y} "
                f"white={is_white}"
            )

            return (
                x,
                y,
            )

    raise RuntimeError(
        "Не удалось найти внутри центрального сообщения точку, "
        "у которой контекстное меню содержит Copy Text / Copy Post Link."
    )

def normalize_tme_link(
    value: str,
) -> str:
    value = value.strip().strip(
        ".,);]}>"
    )

    if value.lower().startswith(
        "t.me/"
    ):
        return "https://" + value

    return value


def derive_channel_link(
    post_link: str,
) -> str:
    if not post_link:
        return ""

    match = re.match(
        r"(?i)^(https?://t\.me/c/\d+)/\d+(?:\?.*)?$",
        post_link,
    )

    if match:
        return match.group(1)

    match = re.match(
        r"(?i)^(https?://t\.me/[A-Za-z0-9_+.-]+)/\d+(?:\?.*)?$",
        post_link,
    )

    if match:
        return match.group(1)

    return ""


def find_source_channel_link(
    items: list[dict[str, Any]],
    window_rect: Rect,
    post_link: str,
) -> str:
    # V32: Source Post Link is authoritative when it can directly
    # identify the Telegram source channel. UIA may expose unrelated links
    # such as t.me/addlist/..., so those must not override the post-derived
    # channel link.
    derived = derive_channel_link(
        post_link
    )

    if derived:
        log(
            "SOURCE CHANNEL LINK V32 derived_from_post_link "
            f"post_link={post_link!r} "
            f"channel_link={derived!r}"
        )
        return derived

    tme_candidates = []

    join_rects = [
        item["rect"]
        for item in items
        if normalized_text(
            item["text"]
        ).lower()
        in JOIN_WORDS
    ]

    for item in items:
        text = item["text"]

        for match in TME_RE.finditer(
            text
        ):
            link = normalize_tme_link(
                match.group(0)
            )

            if re.match(
                r"(?i)^https?://t\.me/addlist(?:/|$)",
                link,
            ):
                log(
                    "SOURCE CHANNEL LINK V32 skip_service_link "
                    f"link={link!r}"
                )
                continue

            rect = item["rect"]

            # Prefer header/right-profile links and links close to JOIN.
            score = 0.0

            if rect.top <= (
                window_rect.top
                + window_rect.height
                * 0.40
            ):
                score -= 30

            if rect.left >= (
                window_rect.left
                + window_rect.width
                * 0.55
            ):
                score -= 15

            if join_rects:
                join_distance = min(
                    math.hypot(
                        rect.cx
                        - join.cx,
                        rect.cy
                        - join.cy,
                    )
                    for join in join_rects
                )
                score += (
                    join_distance
                    * 0.04
                )

            tme_candidates.append(
                (
                    score,
                    link,
                )
            )

    if tme_candidates:
        tme_candidates.sort(
            key=lambda row: row[0]
        )

        return tme_candidates[
            0
        ][1]

    return derive_channel_link(
        post_link
    )


def save_debug_screenshot(
    window,
    index: int,
    suffix: str,
) -> None:
    try:
        LOGS_DIR.mkdir(
            parents=True,
            exist_ok=True,
        )

        path = (
            LOGS_DIR
            / (
                f"debug_{index}_"
                f"{suffix}.png"
            )
        )

        capture_with_screen_grab_retry(
            lambda: window.capture_as_image()
        ).save(path)

        log(
            "DEBUG screenshot="
            + str(path)
        )
    except Exception:
        pass


def resolve_target_message(
    window,
    settings: dict[str, Any],
) -> tuple[
    Rect,
    dict[str, Any],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    items = control_items(
        window,
        stage='source-resolve-target',
        budget_seconds=SOURCE_UIA_READ_BUDGET_SECONDS_V56,
    )

    chat_area = detect_chat_area(
        window,
        settings,
        items,
    )

    hit_blocks = (
        hit_test_message_blocks(
            chat_area,
            items,
            settings,
        )
    )

    tree_blocks = (
        discover_message_blocks(
            window,
            chat_area,
            items,
            settings,
        )
    )

    forwarded_blocks = (
        forwarded_parent_blocks(
            chat_area,
            items,
            settings,
        )
    )

    blocks = dedupe_blocks(
        [
            *hit_blocks,
            *tree_blocks,
            *forwarded_blocks,
        ]
    )

    if not blocks:
        raise RuntimeError(
            "Не найден ни один правдоподобный блок сообщения."
        )

    target, neighbours = (
        choose_target_block(
            blocks,
            chat_area,
        )
    )

    # Safety: never accept nearly the whole chat pane as one message.
    if (
        target["rect"].height
        > chat_area.height
        * settings[
            "max_block_height_percent"
        ]
        / 100
    ):
        raise RuntimeError(
            "Определён слишком большой target block; "
            "похоже на контейнер всей ленты, а не одно сообщение."
        )

    return (
        chat_area,
        target,
        neighbours,
        items,
    )

def visible_menu_texts() -> list[str]:
    return [
        normalized_text(text).lower()
        for _control, text in visible_menu_items()
        if normalized_text(text)
    ]


def source_post_menu_is_valid() -> tuple[
    bool,
    list[str],
]:
    menu = visible_menu_texts()

    copy_text_names = {
        normalized_text(name).lower()
        for name in COPY_TEXT_MENU_NAMES
    }

    copy_link_names = {
        normalized_text(name).lower()
        for name in COPY_POST_LINK_MENU_NAMES
    }

    has_text = any(
        value in copy_text_names
        for value in menu
    )

    has_link = any(
        value in copy_link_names
        for value in menu
    )

    return (
        has_text and has_link,
        menu,
    )


def load_unicode_gray_image(
    path: Path,
) -> np.ndarray:
    if not path.exists():
        raise RuntimeError(
            "Не найден visual template: "
            + str(path)
        )

    raw = np.fromfile(
        str(path),
        dtype=np.uint8,
    )

    image = cv2.imdecode(
        raw,
        cv2.IMREAD_GRAYSCALE,
    )

    if image is None:
        raise RuntimeError(
            "Не удалось декодировать visual template: "
            + str(path)
        )

    return image


def context_menu_roi(
    window,
    click_point: tuple[int, int],
    settings: dict[str, Any],
) -> tuple[
    np.ndarray,
    Rect,
]:
    gray, window_rect = screenshot_gray_and_rect(
        window
    )

    x, y = click_point

    radius_x = max(
        120,
        settings[
            "context_menu_search_radius_x"
        ],
    )

    radius_y = max(
        120,
        settings[
            "context_menu_search_radius_y"
        ],
    )

    area = Rect(
        max(
            window_rect.left,
            x - radius_x,
        ),
        max(
            window_rect.top,
            y - radius_y,
        ),
        min(
            window_rect.right,
            x + radius_x,
        ),
        min(
            window_rect.bottom,
            y + radius_y,
        ),
    )

    local_left = area.left - window_rect.left
    local_top = area.top - window_rect.top
    local_right = area.right - window_rect.left
    local_bottom = area.bottom - window_rect.top

    roi = gray[
        local_top:local_bottom,
        local_left:local_right,
    ]

    return roi, area


def best_icon_match(
    roi: np.ndarray,
    template: np.ndarray,
    settings: dict[str, Any],
) -> dict[str, Any] | None:
    minimum = max(
        0.35,
        settings[
            "context_icon_min_scale"
        ],
    )

    maximum = max(
        minimum,
        settings[
            "context_icon_max_scale"
        ],
    )

    step = max(
        0.01,
        settings[
            "context_icon_scale_step"
        ],
    )

    best = None
    scale = minimum

    while scale <= maximum + 1e-9:
        width = max(
            4,
            int(
                round(
                    template.shape[1]
                    * scale
                )
            ),
        )

        height = max(
            4,
            int(
                round(
                    template.shape[0]
                    * scale
                )
            ),
        )

        if (
            width > roi.shape[1]
            or height > roi.shape[0]
        ):
            scale += step
            continue

        resized = cv2.resize(
            template,
            (
                width,
                height,
            ),
            interpolation=(
                cv2.INTER_AREA
                if scale < 1.0
                else cv2.INTER_CUBIC
            ),
        )

        result = cv2.matchTemplate(
            roi,
            resized,
            cv2.TM_CCOEFF_NORMED,
        )

        (
            _min_value,
            max_value,
            _min_location,
            max_location,
        ) = cv2.minMaxLoc(
            result
        )

        candidate = {
            "score": float(
                max_value
            ),
            "scale": float(
                scale
            ),
            "x": int(
                max_location[0]
            ),
            "y": int(
                max_location[1]
            ),
            "width": width,
            "height": height,
        }

        if (
            best is None
            or candidate["score"]
            > best["score"]
        ):
            best = candidate

        scale += step

    return best


def absolute_icon_box(
    match: dict[str, Any],
    roi_rect: Rect,
) -> Rect:
    left = (
        roi_rect.left
        + match["x"]
    )

    top = (
        roi_rect.top
        + match["y"]
    )

    return Rect(
        left,
        top,
        left + match["width"],
        top + match["height"],
    )


def find_context_menu_icon_pair(
    window,
    click_point: tuple[int, int],
    settings: dict[str, Any],
) -> dict[str, Any] | None:
    """
    The right-click point is valid only when BOTH user-supplied icons are
    visible and arranged as one Telegram/AyuGram context menu:
      Copy Text icon
      Copy Post Link icon
    """
    roi, roi_rect = context_menu_roi(
        window,
        click_point,
        settings,
    )

    copy_text_template = (
        load_unicode_gray_image(
            settings[
                "copy_text_icon_path"
            ]
        )
    )

    copy_link_template = (
        load_unicode_gray_image(
            settings[
                "copy_post_link_icon_path"
            ]
        )
    )

    text_match = best_icon_match(
        roi,
        copy_text_template,
        settings,
    )

    link_match = best_icon_match(
        roi,
        copy_link_template,
        settings,
    )

    if (
        text_match is None
        or link_match is None
    ):
        return None

    threshold = settings[
        "context_icon_threshold"
    ]

    if (
        text_match["score"] < threshold
        or link_match["score"] < threshold
    ):
        log(
            "CONTEXT ICON PAIR V17 "
            "valid=False "
            f"textScore={text_match['score']:.4f} "
            f"linkScore={link_match['score']:.4f}"
        )

        return None

    text_box = absolute_icon_box(
        text_match,
        roi_rect,
    )

    link_box = absolute_icon_box(
        link_match,
        roi_rect,
    )

    x_delta = abs(
        text_box.cx - link_box.cx
    )

    y_delta = (
        link_box.cy
        - text_box.cy
    )

    valid_geometry = (
        x_delta
        <= settings[
            "context_icon_pair_max_x_delta"
        ]
        and y_delta
        >= settings[
            "context_icon_pair_min_y_delta"
        ]
        and y_delta
        <= settings[
            "context_icon_pair_max_y_delta"
        ]
    )

    log(
        "CONTEXT ICON PAIR V17 "
        f"valid={valid_geometry} "
        f"textScore={text_match['score']:.4f} "
        f"linkScore={link_match['score']:.4f} "
        f"textBox={text_box.left},{text_box.top},"
        f"{text_box.right},{text_box.bottom} "
        f"linkBox={link_box.left},{link_box.top},"
        f"{link_box.right},{link_box.bottom} "
        f"xDelta={x_delta} "
        f"yDelta={y_delta}"
    )

    if not valid_geometry:
        return None

    return {
        "copy_text_box": text_box,
        "copy_post_link_box": (
            link_box
        ),
        "copy_text_score": (
            text_match["score"]
        ),
        "copy_post_link_score": (
            link_match["score"]
        ),
    }


def wait_for_context_icon_pair(
    window,
    click_point: tuple[int, int],
    settings: dict[str, Any],
) -> dict[str, Any] | None:
    deadline = (
        time.time()
        + max(
            0.5,
            settings[
                "source_probe_menu_delay"
            ]
            + 0.8,
        )
    )

    while time.time() < deadline:
        check_index_timeout()
        pair = (
            find_context_menu_icon_pair(
                window,
                click_point,
                settings,
            )
        )

        if pair is not None:
            return pair

        time.sleep(0.08)

    return None


def copy_via_context_icon(
    window,
    post_point: tuple[int, int],
    settings: dict[str, Any],
    which: str,
    max_action_attempts: int | None = None,
    *,
    offsets_x_override: tuple[int, ...] | None = None,
    require_v67_text_menu: bool = False,
) -> str:
    """
    V24:
    - right-click the SAME post point on every attempt;
    - require the trusted two-icon context menu pair;
    - click icon / menu-row offsets;
    - never click a distant "safe gutter" between retries;
    - never send Escape internally.
    """
    if which == "text":
        box_key = "copy_text_box"
        label = "Copy Text"
    elif which == "post_link":
        box_key = "copy_post_link_box"
        label = "Copy Post Link"
    else:
        raise ValueError(
            "Unknown context icon action: "
            + which
        )

    offsets = (
        list(offsets_x_override)
        if offsets_x_override is not None
        else (
            settings["context_menu_action_offsets_x"]
            or [0, 42, 72, 96]
        )
    )

    if max_action_attempts is not None:
        offsets = offsets[: max(1, int(max_action_attempts))]

    last_error = None

    for action_attempt, offset_x in enumerate(
        offsets,
        start=1,
    ):
        check_index_timeout()
        sentinel = clear_clipboard()

        mouse_click(
            button="right",
            coords=post_point,
        )

        if require_v67_text_menu:
            menu_kind, evidence = source_v67_menu_kind(
                window, post_point, settings
            )
            if menu_kind != "text":
                # In particular, a Copy Image menu is never a Copy Text
                # menu even if the older icon templates report score=1.0.
                raise RuntimeError(
                    "V67 text menu not confirmed "
                    f"for {label}: kind={menu_kind} evidence={evidence!r}"
                )

        pair = wait_for_context_icon_pair(
            window,
            post_point,
            settings,
        )

        if pair is None:
            # Critical V24 behavior:
            # NOTHING ELSE IS CLICKED.
            # A failed visual menu probe must not mutate Telegram state.
            last_error = RuntimeError(
                "Пара иконок Copy Text + Copy Post Link "
                "не найдена после right-click."
            )

            log(
                "CONTEXT MENU RETRY V24 "
                f"action={label!r} "
                f"attempt={action_attempt} "
                "pair_found=False"
            )

            time.sleep(0.08)
            continue

        box = pair[
            box_key
        ]

        click_x = (
            box.cx
            + offset_x
        )
        click_y = box.cy

        log(
            "CONTEXT ICON CLICK V24 "
            f"action={label!r} "
            f"attempt={action_attempt} "
            f"offsetX={offset_x} "
            f"point={click_x},{click_y}"
        )

        # Preserve previous log marker.
        log(
            "CONTEXT ICON CLICK V19 "
            f"action={label!r} "
            f"attempt={action_attempt} "
            f"offsetX={offset_x} "
            f"point={click_x},{click_y}"
        )

        mouse_click(
            button="left",
            coords=(
                click_x,
                click_y,
            ),
        )

        time.sleep(
            max(
                0.25,
                settings[
                    "context_clipboard_wait"
                ],
            )
        )

        value = pyperclip.paste()

        if (
            isinstance(
                value,
                str,
            )
            and value != sentinel
            and value.strip()
        ):
            log(
                "CONTEXT CLIPBOARD V24 "
                f"action={label!r} "
                f"attempt={action_attempt} "
                f"len={len(value)}"
            )

            log(
                "CONTEXT CLIPBOARD V19 "
                f"action={label!r} "
                f"attempt={action_attempt} "
                f"len={len(value)}"
            )

            return value.strip()

        last_error = RuntimeError(
            f"{label} click did not change clipboard "
            f"(offsetX={offset_x})."
        )

        log(
            "CONTEXT MENU RETRY V24 "
            f"action={label!r} "
            f"attempt={action_attempt} "
            f"offsetX={offset_x} "
            "clipboard_changed=False"
        )

        # Do not clean up by clicking anywhere else.
        # Next iteration simply right-clicks the SAME post point again.
        time.sleep(0.08)

    if last_error is not None:
        raise last_error

    raise RuntimeError(
        f"{label} не удалось выполнить."
    )

def source_uia_text_looks_real(
    value: str,
    settings: dict[str, Any],
) -> bool:
    """
    V26: decide whether UIA exposed something that looks like real
    message/caption text rather than a tiny Telegram label.
    """
    text = normalized_text(value)

    if len(text) < settings["source_probe_uia_min_text_chars"]:
        return False

    lowered = text.casefold()

    if lowered in {
        "search",
        "chat menu",
        "go back",
        "info",
        "message",
        "sender",
        "time",
        "views",
        "reactions",
        "photo",
        "video",
        "media type",
        "filename",
        "file size",
        "duration",
        "download",
    }:
        return False

    alpha_count = sum(
        1
        for char in text
        if char.isalpha()
    )

    if alpha_count < 8:
        return False

    words = re.findall(
        r"[^\W\d_]{2,}",
        text,
        flags=re.UNICODE,
    )

    if len(words) < 3:
        return False

    return True


def _source_fast_normalized_text(value: str) -> str:
    text = normalized_text(value).casefold()

    # Links/usernames and clock-like metadata are weak identity signals and
    # can change independently of the actual post body.
    text = re.sub(r"(?i)https?://\S+", " ", text)
    text = re.sub(r"(?i)(?:^|\s)t\.me/\S+", " ", text)
    text = re.sub(r"(?<!\w)@[A-Za-z0-9_]+", " ", text)
    text = re.sub(r"(?<!\d)\d{1,2}:\d{2}(?!\d)", " ", text)
    text = re.sub(r"[^\w]+", " ", text, flags=re.UNICODE)

    return " ".join(text.split())


def _source_fast_tokens(value: str) -> set[str]:
    normalized = _source_fast_normalized_text(value)

    return {
        token
        for token in re.findall(
            r"[^\W_]{3,}",
            normalized,
            flags=re.UNICODE,
        )
        if len(token) >= 3
    }


def source_fast_text_similarity(
    reference_text: str,
    candidate_text: str,
) -> float:
    reference = _source_fast_normalized_text(reference_text)
    candidate = _source_fast_normalized_text(candidate_text)

    if (
        len(reference) < SOURCE_FAST_TEXT_MIN_REFERENCE_CHARS
        or len(candidate) < 12
    ):
        return 0.0

    reference_tokens = _source_fast_tokens(reference)
    candidate_tokens = _source_fast_tokens(candidate)

    if not reference_tokens or not candidate_tokens:
        return 0.0

    shared = reference_tokens & candidate_tokens
    reference_coverage = len(shared) / len(reference_tokens)
    smaller_coverage = len(shared) / min(
        len(reference_tokens),
        len(candidate_tokens),
    )

    sequence_score = SequenceMatcher(
        None,
        reference[:1800],
        candidate[:1800],
    ).ratio()

    # Reference coverage matters most because the forwarded copy may contain
    # an extra promo tail that the source post no longer has after an edit.
    token_score = (
        reference_coverage * 0.72
        + smaller_coverage * 0.28
    )

    return max(sequence_score, token_score)


def source_reference_text_from_forwarded_block(
    block: dict[str, Any],
    forwarded_item: dict[str, Any],
    settings: dict[str, Any],
) -> str:
    candidates: list[tuple[float, str]] = []
    forwarded_text = normalized_text(
        forwarded_item.get("text", "")
    )

    for item in block.get("items", []):
        text = normalized_text(
            item.get("text", "")
        )

        if not text:
            continue

        if text == forwarded_text:
            continue

        if not source_uia_text_looks_real(
            text,
            settings,
        ):
            continue

        alpha_count = sum(
            1
            for char in text
            if char.isalpha()
        )

        # Prefer a substantial caption/body. Penalize giant combined controls
        # that still contain the Forwarded-from header, but keep them as a
        # fallback because some AyuGram builds expose only one combined Group.
        score = float(alpha_count)

        if contains_forwarded(text):
            score *= 0.72

        candidates.append((score, text))

    if not candidates:
        log(
            "SOURCE FAST REFERENCE V37 unavailable "
            f"index={_current_index_text()}"
        )
        return ""

    candidates.sort(
        key=lambda row: row[0],
        reverse=True,
    )

    reference = candidates[0][1][:2400]

    log(
        "SOURCE FAST REFERENCE V37 "
        f"index={_current_index_text()} "
        f"len={len(reference)} "
        f"snippet={reference[:180]!r}"
    )

    return reference


def _source_v39_contains_any(value: str, needles: tuple[str, ...]) -> bool:
    lowered = normalized_text(value).casefold()
    return any(needle in lowered for needle in needles)


SOURCE_V39_PIN_MARKERS = (
    "pinned message",
    "закрепленное сообщение",
    "закреплённое сообщение",
)

SOURCE_V39_SUBSCRIBER_MARKERS = (
    "subscribers",
    "subscriber",
    "подписчиков",
    "подписчика",
    "подписчик",
)

SOURCE_V39_BOTTOM_MARKERS = (
    "join channel",
    "discuss",
    "вступить в канал",
    "обсудить",
)

# V40 TextBlock queue. These are deliberately code-local constants rather
# than config knobs: the new path is only a fast visual prefix and the proven
# V26/V25 fallback remains authoritative when visual segmentation is unsure.
SOURCE_V40_MAX_TEXT_BLOCK_POINTS = 6
SOURCE_V40_SIMPLE_BUDGET_SECONDS = 14.0
SOURCE_V40_LIGHT_MIN_CHANNEL = 228
SOURCE_V40_LIGHT_MAX_SPREAD = 28
SOURCE_V40_MIN_LIGHT_REGION_FILL = 0.72
SOURCE_V40_DARK_TEXT_MAX_GRAY = 188

SOURCE_V40_COPY_IMAGE_MENU_NAMES = (
    "copy image",
    "copy photo",
    "копировать изображение",
    "копировать картинку",
    "копировать фото",
)


# V41: narrow geometry-only protection. Telegram's reaction/footer chrome may
# look like a high-confidence light text band to V40. Keep these limits local
# to SourcePost; do not modify the existing V26/V25 fallback algorithms.
SOURCE_V41_FOOTER_STRIP_PX = 44
SOURCE_V41_FOOTER_EDGE_PX = 115
SOURCE_V41_FOOTER_REGION_MAX_HEIGHT_PX = 54
SOURCE_V41_FOOTER_REGION_NEAR_BOTTOM_PX = 100


def source_interactive_footer_point_v41(
    point: tuple[int, int],
    bubble_rect: Rect,
    region_rect: Rect | None = None,
) -> bool:
    """Reject footer/actions and isolated reaction rows, not body captions."""
    x, y = point
    if not bubble_rect.contains_point(x, y):
        return False

    # Entire bottom strip: timestamps/actions/participation buttons.
    if y >= bubble_rect.bottom - SOURCE_V41_FOOTER_STRIP_PX:
        return True

    # Reaction icons live on the LEFT of the last message rows; the RIGHT
    # counterpart carries view counts / time and other clickable chrome.
    footer_zone_top = bubble_rect.bottom - max(
        70, min(100, int(bubble_rect.height * 0.15))
    )
    if y >= footer_zone_top and (
        x <= bubble_rect.left + SOURCE_V41_FOOTER_EDGE_PX
        or x >= bubble_rect.right - SOURCE_V41_FOOTER_EDGE_PX
    ):
        return True

    # V40's failing (722,866) came from a detached 42px-high WHITE
    # rectangle at the foot of a 684px tall Telegram ListItem. A small
    # standalone strip there is interactive chrome, even if its fill is high.
    if (
        region_rect is not None
        and region_rect.height <= SOURCE_V41_FOOTER_REGION_MAX_HEIGHT_PX
        and region_rect.bottom
        >= bubble_rect.bottom - SOURCE_V41_FOOTER_REGION_NEAR_BOTTOM_PX
    ):
        return True

    return False


def source_reaction_overlay_in_rgb_v41(
    rgb: np.ndarray,
    window_rect: Rect,
    pane: Rect,
    bubbles: list[dict[str, Any]],
) -> bool:
    """Conservative recognition of the LARGE red heart + washed-out UI.

    A red prize photo alone MUST NOT trigger this guard. Both a large red
    connected shape inside a source bubble and a near-white, desaturated
    left sidebar (as seen in the real 21469 frames) are required.
    """
    if rgb.ndim != 3 or rgb.shape[2] != 3 or rgb.size == 0:
        return False

    height, width = rgb.shape[:2]
    sidebar_right = min(width, pane.left - window_rect.left - 20)
    sidebar_bottom = min(height, pane.bottom - window_rect.top - 30)
    sidebar_top = max(0, pane.top - window_rect.top + 30)
    if sidebar_right < 180 or sidebar_bottom - sidebar_top < 100:
        return False

    sidebar = rgb[sidebar_top:sidebar_bottom, 8:sidebar_right]
    # Faded Telegram view is almost white: original dark sidebar text/icons
    # disappear. Only the strong conjunction below authorizes a recovery.
    if (
        float(sidebar.mean()) < 246.0
        or float(np.mean(sidebar.min(axis=2) < 105)) > 0.015
    ):
        return False

    for bubble in bubbles[:2]:
        rect = bubble["rect"].clipped(pane).clipped(window_rect)
        x0 = max(0, rect.left - window_rect.left)
        x1 = min(width, x0 + min(rect.width, 670))
        y0 = max(0, rect.top - window_rect.top + 20)
        y1 = min(height, rect.bottom - window_rect.top - 25)
        if x1 - x0 < 120 or y1 - y0 < 120:
            continue
        patch = rgb[y0:y1, x0:x1]
        red = (
            (patch[:, :, 0] >= 165)
            & (patch[:, :, 1] <= 125)
            & (patch[:, :, 2] <= 125)
            & (patch[:, :, 0] >= patch[:, :, 1].astype(np.int16) * 1.65)
            & (patch[:, :, 0] >= patch[:, :, 2].astype(np.int16) * 1.65)
        ).astype(np.uint8)
        if not np.any(red):
            continue
        _n, _labels, stats, _centers = cv2.connectedComponentsWithStats(
            red, connectivity=8
        )
        if any(
            int(area) >= 7000 and int(w) >= 95 and int(h) >= 95
            for _x, _y, w, h, area in stats[1:]
        ):
            return True

    return False


def source_reaction_overlay_visible_v41(window, pane: Rect, bubbles) -> bool:
    """Fail-closed on screenshot errors: no new fatal screen dependency."""
    try:
        rgb, window_rect = screenshot_rgb_and_rect_v40(window)
        return source_reaction_overlay_in_rgb_v41(
            rgb, window_rect, pane, bubbles
        )
    except RecoverableScannerUncertainError:
        raise
    except Exception as exception:
        log(
            "SOURCE REACTION OVERLAY CHECK V41 "
            f"error={exception!r} action='unavailable'"
        )
        return False


def detect_source_message_pane_v39(
    window,
    source_items: list[dict[str, Any]],
    fallback_chat_area: Rect,
) -> Rect:
    """
    V39 SimplePath: isolate only the right-side message pane before probing.

    Telegram/AyuGram layouts vary, so this deliberately combines weak clues:
    header markers (subscribers / pinned message), bottom actions
    (Join Channel / Discuss), large right-side message containers, and the
    already proven legacy chat-area geometry as a fallback.
    """
    window_rect = rect_of(window)
    if window_rect is None:
        return fallback_chat_area

    width = max(1, window_rect.width)
    right_side_min_x = window_rect.left + int(width * 0.30)

    pinned = []
    subscribers = []
    bottom_actions = []
    content_rects = []

    for item in source_items:
        rect = item.get("rect")
        if rect is None or rect.right <= right_side_min_x:
            continue

        value = item.get("text", "")

        if _source_v39_contains_any(value, SOURCE_V39_PIN_MARKERS):
            pinned.append(rect)

        if _source_v39_contains_any(value, SOURCE_V39_SUBSCRIBER_MARKERS):
            subscribers.append(rect)

        if _source_v39_contains_any(value, SOURCE_V39_BOTTOM_MARKERS):
            if rect.top > window_rect.top + int(window_rect.height * 0.55):
                bottom_actions.append(rect)

        control_type = normalized_text(item.get("type", "")).casefold()
        if control_type not in {"listitem", "group", "custom", "document"}:
            continue

        normalized_value = normalized_text(value)
        if len(normalized_value) < 18:
            continue
        if sum(1 for char in normalized_value if char.isalpha()) < 8:
            continue

        clipped = rect.clipped(fallback_chat_area)
        if clipped.width <= 0 or clipped.height <= 0:
            continue

        if (
            rect.width >= width * 0.38
            and rect.right >= window_rect.right - 60
            and rect.left >= window_rect.left + width * 0.22
            and rect.height >= 70
        ):
            content_rects.append(rect)

    left = fallback_chat_area.left
    top = fallback_chat_area.top
    right = fallback_chat_area.right
    bottom = fallback_chat_area.bottom

    if content_rects:
        content_left = min(rect.left for rect in content_rects)
        left = max(left, content_left - 4)
    else:
        marker_rects = pinned + subscribers
        if marker_rects:
            marker_left = min(rect.left for rect in marker_rects)
            left = max(left, marker_left - max(36, int(width * 0.045)))

    if pinned:
        header_bottom = max(rect.bottom for rect in pinned)
        top = max(top, header_bottom + 4)
    elif subscribers:
        header_bottom = max(rect.bottom for rect in subscribers)
        top = max(top, header_bottom + 10)

    if bottom_actions:
        action_top = min(rect.top for rect in bottom_actions)
        if action_top > top + 180:
            bottom = min(window_rect.bottom - 6, action_top - 6)

    # Keep the pane sane. The legacy area is the safety net, never throw away
    # source probing just because one marker had a strange UIA rectangle.
    if right - left < 260 or bottom - top < 220:
        pane = fallback_chat_area
        used_fallback = True
    else:
        pane = Rect(left, top, right, bottom)
        used_fallback = False

    log(
        "SOURCE SIMPLE PANE V39 "
        f"pane={pane.left},{pane.top},{pane.right},{pane.bottom} "
        f"pinned={len(pinned)} subscribers={len(subscribers)} "
        f"bottom_actions={len(bottom_actions)} "
        f"content_rects={len(content_rects)} "
        f"fallback={used_fallback}"
    )

    return pane


def source_message_bubbles_v39(
    source_items: list[dict[str, Any]],
    pane: Rect,
    settings: dict[str, Any],
    reference_text: str = "",
) -> list[dict[str, Any]]:
    """Return at most three plausible message containers near pane center."""
    candidates = []
    reference_enabled = (
        len(_source_fast_normalized_text(reference_text))
        >= SOURCE_FAST_TEXT_MIN_REFERENCE_CHARS
    )

    for item in source_items:
        rect = item.get("rect")
        if rect is None or not rect.intersects(pane):
            continue

        text_value = item.get("text", "")
        if not source_uia_text_looks_real(text_value, settings):
            continue

        if (
            _source_v39_contains_any(text_value, SOURCE_V39_PIN_MARKERS)
            or _source_v39_contains_any(text_value, SOURCE_V39_SUBSCRIBER_MARKERS)
            or _source_v39_contains_any(text_value, SOURCE_V39_BOTTOM_MARKERS)
        ):
            continue

        clipped = rect.clipped(pane)
        if clipped.width < max(220, int(pane.width * 0.34)):
            continue
        if clipped.height < 48:
            continue

        control_type = normalized_text(item.get("type", "")).casefold()
        if control_type not in {"listitem", "group", "custom", "document", "text"}:
            continue

        if clipped.contains_y(pane.cy):
            gap = 0
        elif clipped.bottom < pane.cy:
            gap = pane.cy - clipped.bottom
        else:
            gap = clipped.top - pane.cy

        similarity = (
            source_fast_text_similarity(reference_text, text_value)
            if reference_enabled
            else 0.0
        )

        candidates.append(
            {
                "item": item,
                "rect": clipped,
                "text": text_value,
                "type": control_type,
                "gap": gap,
                "similarity": similarity,
                "fast_match": (
                    reference_enabled
                    and similarity >= SOURCE_FAST_TEXT_MIN_SCORE
                ),
            }
        )

    candidates.sort(
        key=lambda row: (
            0 if row["fast_match"] else 1,
            -row["similarity"] if row["fast_match"] else 0.0,
            row["gap"],
            abs(row["rect"].cy - pane.cy),
            -row["rect"].width,
            -min(row["rect"].height, pane.height),
        )
    )

    result = []
    seen_rects = set()
    for row in candidates:
        rect = row["rect"]
        key = (rect.left, rect.top, rect.right, rect.bottom)
        if key in seen_rects:
            continue
        seen_rects.add(key)
        result.append(row)
        if len(result) >= 3:
            break

    log(
        "SOURCE SIMPLE BUBBLES V39 "
        f"count={len(result)} "
        "rows="
        + repr([
            {
                "type": row["type"],
                "gap": row["gap"],
                "score": round(row["similarity"], 3),
                "rect": (
                    row["rect"].left,
                    row["rect"].top,
                    row["rect"].right,
                    row["rect"].bottom,
                ),
                "text": normalized_text(row["text"])[:100],
            }
            for row in result
        ])
    )

    return result


def screenshot_rgb_and_rect_v40(
    window,
) -> tuple[np.ndarray, Rect]:
    """Capture one RGB frame for V40 visual text-block segmentation."""
    window_rect = rect_of(window)
    if window_rect is None:
        raise RuntimeError(
            "Не удалось определить rect окна для V40 visual text blocks."
        )

    image = capture_with_screen_grab_retry(
        lambda: window.capture_as_image()
    ).convert("RGB")

    return np.array(image), window_rect


def _source_v40_odd(value: int, minimum: int = 3) -> int:
    value = max(minimum, int(value))
    return value if value % 2 else value + 1


def _source_v40_light_regions(
    rgb_crop: np.ndarray,
) -> list[dict[str, Any]]:
    """
    Find broad horizontal light Telegram surfaces without letting a large
    embedded photo merge with the caption area.

    The key signal is a long near-white run that persists across many rows.
    This works for both caption-above-photo and photo-above-caption layouts.
    """
    if rgb_crop.size == 0 or rgb_crop.ndim != 3:
        return []

    minimum = rgb_crop.min(axis=2)
    maximum = rgb_crop.max(axis=2)
    light = (
        (minimum >= SOURCE_V40_LIGHT_MIN_CHANNEL)
        & ((maximum - minimum) <= SOURCE_V40_LIGHT_MAX_SPREAD)
    ).astype(np.uint8) * 255

    height, width = light.shape[:2]
    kernel_w = _source_v40_odd(min(31, max(11, int(width * 0.045))))

    # Horizontal-only closing fills letter-sized holes in the white bubble but
    # does not vertically glue a photo to the caption/body below or above it.
    closed = cv2.morphologyEx(
        light,
        cv2.MORPH_CLOSE,
        cv2.getStructuringElement(cv2.MORPH_RECT, (kernel_w, 1)),
        iterations=2,
    )

    min_run_width = max(150, int(width * 0.15))
    row_runs: list[tuple[int, int, int]] = []

    for row_index in range(height):
        row = closed[row_index] > 0
        best_start = 0
        best_end = 0
        best_width = 0
        run_start: int | None = None

        for x, enabled in enumerate(np.append(row, False)):
            if enabled and run_start is None:
                run_start = x
                continue
            if enabled or run_start is None:
                continue

            run_width = x - run_start
            if run_width > best_width:
                best_start = run_start
                best_end = x
                best_width = run_width
            run_start = None

        row_runs.append((best_start, best_end, best_width))

    active = np.array(
        [run[2] >= min_run_width for run in row_runs],
        dtype=np.uint8,
    ).reshape(-1, 1) * 255

    # Bridge tiny vertical gaps made by anti-aliased text lines.
    active = cv2.morphologyEx(
        active,
        cv2.MORPH_CLOSE,
        np.ones((5, 1), dtype=np.uint8),
        iterations=1,
    ).reshape(-1) > 0

    regions: list[dict[str, Any]] = []
    start: int | None = None

    for row_index, enabled in enumerate(active.tolist() + [False]):
        if enabled and start is None:
            start = row_index
            continue
        if enabled or start is None:
            continue

        end = row_index
        if end - start < 24:
            start = None
            continue

        accepted_runs = [
            row_runs[row]
            for row in range(start, end)
            if row_runs[row][2] >= min_run_width
        ]
        if not accepted_runs:
            start = None
            continue

        x0 = int(np.median([run[0] for run in accepted_runs]))
        x1 = int(np.median([run[1] for run in accepted_runs]))
        if x1 - x0 < min_run_width:
            start = None
            continue

        original_light = light[start:end, x0:x1]
        if original_light.size == 0:
            start = None
            continue

        fill = float(np.count_nonzero(original_light)) / float(original_light.size)
        if fill < SOURCE_V40_MIN_LIGHT_REGION_FILL:
            start = None
            continue

        regions.append(
            {
                "x": x0,
                "y": start,
                "w": x1 - x0,
                "h": end - start,
                "fill": fill,
            }
        )
        start = None

    regions.sort(
        key=lambda row: (
            -row["fill"],
            row["y"],
            -(row["w"] * row["h"]),
        )
    )
    return regions

def _source_v40_dark_text_bands(
    rgb_region: np.ndarray,
) -> list[dict[str, Any]]:
    """Return line-like dark-pixel bands inside a proven light region."""
    if rgb_region.size == 0:
        return []

    gray = cv2.cvtColor(rgb_region, cv2.COLOR_RGB2GRAY)
    height, width = gray.shape[:2]
    margin_x = max(8, min(18, int(width * 0.035)))
    if width <= margin_x * 2 + 20:
        return []

    inner = gray[:, margin_x:width - margin_x]
    dark = inner < SOURCE_V40_DARK_TEXT_MAX_GRAY
    row_counts = dark.sum(axis=1)
    min_row_ink = max(8, int(inner.shape[1] * 0.018))
    active = row_counts >= min_row_ink

    # Bridge tiny anti-aliasing/line gaps, but do not merge whole paragraphs
    # into one giant block.
    if active.size >= 3:
        bridged = active.copy()
        for row in range(1, active.size - 1):
            if not bridged[row] and active[row - 1] and active[row + 1]:
                bridged[row] = True
        active = bridged

    bands: list[dict[str, Any]] = []
    start: int | None = None
    for row, enabled in enumerate(active.tolist() + [False]):
        if enabled and start is None:
            start = row
            continue
        if enabled or start is None:
            continue

        end = row
        if end - start < 3:
            start = None
            continue

        sub = dark[start:end, :]
        ys, xs = np.where(sub)
        if xs.size < 28:
            start = None
            continue

        span = int(xs.max() - xs.min() + 1)
        if span < 42:
            start = None
            continue

        # Use a point roughly one quarter into the visible ink. This tends to
        # land on ordinary body text rather than bubble borders/timestamps.
        x_quantile = int(np.quantile(xs, 0.25))
        x = margin_x + x_quantile
        y = int((start + end - 1) / 2)
        ink = int(xs.size)

        bands.append(
            {
                "x": x,
                "y": y,
                "span": span,
                "ink": ink,
                "height": end - start,
            }
        )
        start = None

    bands.sort(
        key=lambda row: (
            row["y"],
            -row["ink"],
            -row["span"],
        )
    )
    return bands


def source_visual_text_block_points_v40(
    window,
    pane: Rect,
    bubbles: list[dict[str, Any]],
) -> list[tuple[int, int]]:
    """
    V40: split the selected message bubble into visual text candidates.

    The detector looks for broad light/low-colour-spread Telegram surfaces,
    then line-like dark ink inside those surfaces. This intentionally ignores
    semantic OCR: text drawn inside colourful media is low priority while
    normal black body text on the light Telegram bubble is high priority.
    """
    try:
        rgb, window_rect = screenshot_rgb_and_rect_v40(window)
    except RecoverableScannerUncertainError:
        raise
    except Exception as exception:
        log(
            "SOURCE TEXT BLOCK SCREEN V40 "
            f"error={exception!r} action='skip-visual'"
        )
        return []

    raw: list[dict[str, Any]] = []

    for bubble_rank, bubble in enumerate(bubbles[:2], start=1):
        bubble_rect = bubble["rect"].clipped(pane).clipped(window_rect)
        if bubble_rect.width < 120 or bubble_rect.height < 50:
            continue

        left = bubble_rect.left - window_rect.left
        top = bubble_rect.top - window_rect.top
        right = bubble_rect.right - window_rect.left
        bottom = bubble_rect.bottom - window_rect.top
        crop = rgb[top:bottom, left:right]
        if crop.size == 0:
            continue

        regions = _source_v40_light_regions(crop)
        log(
            "SOURCE TEXT REGIONS V40 "
            f"bubble={bubble_rank} rect="
            f"{bubble_rect.left},{bubble_rect.top},"
            f"{bubble_rect.right},{bubble_rect.bottom} "
            f"regions="
            + repr([
                (
                    row["x"], row["y"], row["w"], row["h"],
                    round(row["fill"], 3),
                )
                for row in regions[:8]
            ])
        )

        for region in regions[:4]:
            abs_left = bubble_rect.left + int(region["x"])
            abs_top = bubble_rect.top + int(region["y"])
            abs_right = abs_left + int(region["w"])
            abs_bottom = abs_top + int(region["h"])
            region_rect = Rect(abs_left, abs_top, abs_right, abs_bottom).clipped(pane)

            # Skip tiny header-like light strips at the very top of the
            # message. They often contain sender/Forwarded-from chrome rather
            # than the post body.
            if (
                region_rect.top <= bubble_rect.top + 8
                and region_rect.bottom <= bubble_rect.top + 72
            ):
                continue

            local_x0 = max(0, region_rect.left - bubble_rect.left)
            local_y0 = max(0, region_rect.top - bubble_rect.top)
            local_x1 = min(crop.shape[1], region_rect.right - bubble_rect.left)
            local_y1 = min(crop.shape[0], region_rect.bottom - bubble_rect.top)
            region_crop = crop[local_y0:local_y1, local_x0:local_x1]

            for band in _source_v40_dark_text_bands(region_crop):
                point = (
                    region_rect.left + int(band["x"]),
                    region_rect.top + int(band["y"]),
                )
                if not pane.contains_point(*point):
                    continue
                if not bubble_rect.contains_point(*point):
                    continue
                if source_interactive_footer_point_v41(
                    point, bubble_rect, region_rect
                ):
                    log(
                        "SOURCE FOOTER SKIP V41 "
                        f"point={point[0]},{point[1]} "
                        f"bubble={bubble_rank} origin='v40-visual'"
                    )
                    continue

                raw.append(
                    {
                        "point": point,
                        "bubble": bubble_rank,
                        "fill": float(region["fill"]),
                        "ink": int(band["ink"]),
                        "span": int(band["span"]),
                        "y": point[1],
                        "region": region_rect,
                    }
                )

    # Strong light-region confidence first, then preserve human-like top to
    # bottom reading order inside equally good Telegram body regions.
    raw.sort(
        key=lambda row: (
            -row["fill"],
            row["bubble"],
            row["y"],
            -row["ink"],
            -row["span"],
        )
    )

    points: list[tuple[int, int]] = []
    for row in raw:
        point = row["point"]
        if any(
            abs(point[0] - existing[0]) <= 18
            and abs(point[1] - existing[1]) <= 12
            for existing in points
        ):
            continue

        points.append(point)
        region_rect = row["region"]
        log(
            "SOURCE TEXT BLOCK POINT V40 "
            f"point={point[0]},{point[1]} "
            f"bubble={row['bubble']} fill={row['fill']:.3f} "
            f"ink={row['ink']} span={row['span']} "
            f"region={region_rect.left},{region_rect.top},"
            f"{region_rect.right},{region_rect.bottom}"
        )

        if len(points) >= SOURCE_V40_MAX_TEXT_BLOCK_POINTS:
            break

    log(
        "SOURCE TEXT BLOCKS V40 "
        f"returned={len(points)} first={points!r}"
    )
    return points


def source_text_block_probe_points_v40(
    window,
    fallback_chat_area: Rect,
    settings: dict[str, Any],
    *,
    source_items: list[dict[str, Any]],
    reference_text: str = "",
) -> list[tuple[int, int]]:
    """Build the new V40 queue: real UIA text first, visual body text next."""
    pane = detect_source_message_pane_v39(
        window,
        source_items,
        fallback_chat_area,
    )
    bubbles = source_message_bubbles_v39(
        source_items,
        pane,
        settings,
        reference_text=reference_text,
    )

    uia_points: list[tuple[int, int]] = []
    for bubble_rank, bubble in enumerate(bubbles[:2], start=1):
        bubble_rect = bubble["rect"]
        bubble_item = bubble["item"]
        direct_children: list[tuple[Rect, dict[str, Any]]] = []

        for item in source_items:
            if item is bubble_item:
                continue
            rect = item.get("rect")
            if rect is None:
                continue
            control_type = normalized_text(item.get("type", "")).casefold()
            if control_type not in {"text", "document", "edit", "hyperlink"}:
                continue
            if not source_uia_text_looks_real(item.get("text", ""), settings):
                continue

            clipped = rect.clipped(bubble_rect).clipped(pane)
            if clipped.width < 36 or clipped.height < 10 or clipped.height > 220:
                continue
            own_area = max(1, rect.width * rect.height)
            clipped_area = max(0, clipped.width * clipped.height)
            if clipped_area / own_area < 0.70:
                continue

            direct_children.append((clipped, item))

        direct_children.sort(
            key=lambda row: (row[0].top, abs(row[0].cy - pane.cy), -row[0].width)
        )
        for child_rect, _child_item in direct_children[:3]:
            point = (
                int(child_rect.left + child_rect.width * 0.25),
                child_rect.cy,
            )
            if pane.contains_point(*point) and bubble_rect.contains_point(*point):
                if source_interactive_footer_point_v41(point, bubble_rect):
                    log(
                        "SOURCE FOOTER SKIP V41 "
                        f"point={point[0]},{point[1]} "
                        f"bubble={bubble_rank} origin='v40-uia'"
                    )
                    continue
                uia_points.append(point)
                log(
                    "SOURCE TEXT UIA POINT V40 "
                    f"point={point[0]},{point[1]} bubble={bubble_rank} "
                    f"rect={child_rect.left},{child_rect.top},"
                    f"{child_rect.right},{child_rect.bottom}"
                )

    visual_points = source_visual_text_block_points_v40(
        window,
        pane,
        bubbles,
    )

    points = merge_probe_points(uia_points, visual_points)
    points = points[:SOURCE_V40_MAX_TEXT_BLOCK_POINTS]
    log(
        "SOURCE TEXT QUEUE V40 "
        f"uia={len(uia_points)} visual={len(visual_points)} "
        f"returned={len(points)} first={points!r}"
    )
    return points


def source_menu_kind_v40() -> tuple[str, list[str]]:
    """Classify an already-open Telegram context menu by UIA labels."""
    names = [normalized_text(text).casefold() for _control, text in visible_menu_items()]
    name_set = set(names)
    copy_text = {normalized_text(name).casefold() for name in COPY_TEXT_MENU_NAMES}
    copy_link = {normalized_text(name).casefold() for name in COPY_POST_LINK_MENU_NAMES}
    copy_image = {normalized_text(name).casefold() for name in SOURCE_V40_COPY_IMAGE_MENU_NAMES}

    has_text = bool(name_set & copy_text)
    has_link = bool(name_set & copy_link)
    has_image = bool(name_set & copy_image)

    if has_link and has_text:
        return "text", names
    if has_link and has_image and not has_text:
        return "media", names
    return "unknown", names


def wait_for_source_menu_kind_v40(
    timeout_seconds: float = 0.65,
) -> tuple[str, list[str]]:
    deadline = time.perf_counter() + max(0.10, timeout_seconds)
    last_names: list[str] = []
    while time.perf_counter() < deadline:
        check_index_timeout()
        kind, names = source_menu_kind_v40()
        if names:
            last_names = names
        if kind != "unknown":
            return kind, names
        time.sleep(0.05)
    return "unknown", last_names


def source_simple_path_probe_points_v39(
    window,
    fallback_chat_area: Rect,
    settings: dict[str, Any],
    *,
    source_items: list[dict[str, Any]],
    reference_text: str = "",
) -> list[tuple[int, int]]:
    """
    New simple primary path.

    1. isolate the right message pane;
    2. rank only 1-3 visible message containers near its center;
    3. prefer actual small UIA text descendants inside the bubble;
    4. otherwise try a few upper/middle coordinates inside the SAME bubble.

    The old V26/V25 machinery remains an untouched fallback after these points.
    """
    pane = detect_source_message_pane_v39(
        window,
        source_items,
        fallback_chat_area,
    )
    bubbles = source_message_bubbles_v39(
        source_items,
        pane,
        settings,
        reference_text=reference_text,
    )

    raw: list[tuple[int, int, str]] = []

    for bubble_rank, bubble in enumerate(bubbles, start=1):
        bubble_rect = bubble["rect"]
        bubble_item = bubble["item"]

        direct_children = []
        for item in source_items:
            if item is bubble_item:
                continue

            rect = item.get("rect")
            if rect is None:
                continue

            control_type = normalized_text(item.get("type", "")).casefold()
            if control_type not in {"text", "document", "edit", "hyperlink"}:
                continue

            if not source_uia_text_looks_real(item.get("text", ""), settings):
                continue

            clipped = rect.clipped(bubble_rect).clipped(pane)
            if clipped.width < 36 or clipped.height < 10 or clipped.height > 220:
                continue

            # Require most of the child rectangle to belong to this bubble.
            own_area = max(1, rect.width * rect.height)
            clipped_area = max(0, clipped.width * clipped.height)
            if clipped_area / own_area < 0.70:
                continue

            direct_children.append((clipped, item))

        direct_children.sort(
            key=lambda row: (
                abs(row[0].cy - pane.cy),
                row[0].top,
                -row[0].width,
            )
        )

        for child_rect, child_item in direct_children[:3]:
            x = int(child_rect.left + child_rect.width * 0.22)
            y = child_rect.cy
            if pane.contains_point(x, y) and bubble_rect.contains_point(x, y):
                raw.append((x, y, f"bubble{bubble_rank}-uia-text"))

        # Some AyuGram builds expose the entire photo+caption post as one
        # ListItem and no separate Text children. Use only a few simple bands,
        # starting near the top where caption-first posts naturally live.
        # Photo-first/caption-bottom cases are intentionally left to the old
        # V26/V25 fallback rather than growing another complex heuristic here.
        if not direct_children:
            for y_fraction in (0.16, 0.28, 0.40, 0.52):
                y = int(bubble_rect.top + bubble_rect.height * y_fraction)
                x = int(bubble_rect.left + bubble_rect.width * 0.18)
                if pane.contains_point(x, y) and bubble_rect.contains_point(x, y):
                    raw.append((x, y, f"bubble{bubble_rank}-simple-band"))

        # Keep SimplePath intentionally small: the nearest bubble is primary;
        # a second bubble is only a cheap backup. The legacy probe handles more.
        if bubble_rank >= 2:
            break

    points = []
    seen = set()
    for x, y, origin in raw:
        point = (int(x), int(y))
        if point in seen:
            continue
        seen.add(point)
        points.append(point)
        log(
            "SOURCE SIMPLE POINT V39 "
            f"point={point[0]},{point[1]} origin={origin!r}"
        )
        if len(points) >= 8:
            break

    log(
        "SOURCE SIMPLE POINTS V39 "
        f"returned={len(points)} first={points[:8]!r}"
    )

    return points


def source_uia_text_probe_points(
    window,
    chat_area: Rect,
    settings: dict[str, Any],
    *,
    source_items: list[dict[str, Any]] | None = None,
    reference_text: str = "",
) -> list[tuple[int, int]]:
    """
    V26 UIA text-first probing.

    No mouse clicks happen here.

    First prefer actual UIA Text/Document/Edit rectangles.
    If AyuGram only exposes one large Group for photo + caption, generate
    candidates near the bottom of that Group. Then hit-test the points with
    Desktop.from_point and reject explicit Image hits.
    """
    if not settings["source_probe_uia_text_first"]:
        return []

    # capture_source_post already enumerates the source UIA tree once in
    # order to detect chat_area. Reuse that snapshot instead of walking the
    # whole AyuGram tree again; this was a major cost on large channels.
    items = (
        source_items
        if source_items is not None
        else control_items(window)
    )
    candidates = []
    fast_reference_enabled = (
        len(_source_fast_normalized_text(reference_text))
        >= SOURCE_FAST_TEXT_MIN_REFERENCE_CHARS
    )

    for item in items:
        text = item.get("text", "")

        if not source_uia_text_looks_real(
            text,
            settings,
        ):
            continue

        rect = item["rect"]

        if not rect.intersects(chat_area):
            continue

        clipped = rect.clipped(chat_area)

        if clipped.width < 45 or clipped.height < 12:
            continue

        if clipped.contains_y(chat_area.cy):
            vertical_gap = 0
        elif clipped.bottom < chat_area.cy:
            vertical_gap = chat_area.cy - clipped.bottom
        else:
            vertical_gap = clipped.top - chat_area.cy

        if vertical_gap > int(chat_area.height * 0.52):
            continue

        control_type = normalized_text(
            item.get("type", "")
        ).casefold()

        direct = control_type in {
            "text",
            "document",
            "edit",
        }

        similarity = (
            source_fast_text_similarity(
                reference_text,
                text,
            )
            if fast_reference_enabled
            else 0.0
        )

        candidates.append(
            {
                "text": text,
                "type": control_type,
                "rect": clipped,
                "gap": vertical_gap,
                "direct": direct,
                "similarity": similarity,
                "fast_match": (
                    fast_reference_enabled
                    and similarity >= SOURCE_FAST_TEXT_MIN_SCORE
                ),
            }
        )

    candidates.sort(
        key=lambda item: (
            0 if item["fast_match"] else 1,
            -item["similarity"] if item["fast_match"] else 0.0,
            0 if item["direct"] else 1,
            item["gap"],
            abs(item["rect"].cy - chat_area.cy),
            item["rect"].height,
            item["rect"].width,
        )
    )

    candidates = candidates[
        :settings["source_probe_uia_max_controls"]
    ]

    if fast_reference_enabled:
        fast_matches = [
            item
            for item in candidates
            if item["fast_match"]
        ]

        log(
            "SOURCE FAST TEXT PRIORITY V37 "
            f"matches={len(fast_matches)} "
            f"threshold={SOURCE_FAST_TEXT_MIN_SCORE:.2f} "
            "top="
            + repr([
                {
                    "score": round(item["similarity"], 3),
                    "text": normalized_text(item["text"])[:90],
                }
                for item in fast_matches[
                    :SOURCE_FAST_TEXT_MAX_LOG_CANDIDATES
                ]
            ])
        )

    for rank, item in enumerate(
        candidates[:8],
        start=1,
    ):
        rect = item["rect"]
        snippet = normalized_text(
            item["text"]
        )[:120]

        log(
            "SOURCE UIA TEXT ITEM V26 "
            f"rank={rank} "
            f"type={item['type']!r} "
            f"direct={item['direct']} "
            f"gap={item['gap']} "
            f"similarity={item['similarity']:.3f} "
            f"fast_match={item['fast_match']} "
            f"rect={rect.left},{rect.top},{rect.right},{rect.bottom} "
            f"text={snippet!r}"
        )

    raw = []

    for item in candidates:
        rect = item["rect"]

        if item["direct"] and rect.height <= 280:
            # Actual text rectangle.
            for y_fraction in (
                0.50,
                0.30,
                0.70,
            ):
                y = int(
                    rect.top
                    + rect.height * y_fraction
                )

                for x_fraction in (
                    0.18,
                    0.34,
                    0.50,
                ):
                    x = int(
                        rect.left
                        + rect.width * x_fraction
                    )

                    if rect.contains_point(x, y):
                        raw.append(
                            (x, y, "direct-text")
                        )
        else:
            # Large post container: captions are generally below media.
            for bottom_offset in settings[
                "source_probe_uia_bottom_offsets"
            ]:
                y = rect.bottom - bottom_offset

                if not (
                    rect.top + 12
                    <= y
                    <= rect.bottom - 12
                ):
                    continue

                for percent in settings[
                    "source_probe_uia_x_percentages"
                ]:
                    x = int(
                        rect.left
                        + rect.width
                        * percent
                        / 100
                    )

                    if rect.contains_point(x, y):
                        raw.append(
                            (x, y, "message-bottom")
                        )

    # Dedupe raw candidates.
    deduped = []
    seen = set()

    for x, y, origin in raw:
        key = (int(x), int(y))

        if key in seen:
            continue

        seen.add(key)
        deduped.append(
            (int(x), int(y), origin)
        )

    try:
        desktop = Desktop(backend="uia")
    except Exception:
        desktop = None

    strong = []
    weak = []

    for x, y, origin in deduped:
        if not chat_area.contains_point(x, y):
            continue

        hit_type = ""
        hit_text = ""
        hit_rect = None

        if desktop is not None:
            try:
                hit = desktop.from_point(x, y)
                hit_type = normalized_text(
                    hit.element_info.control_type
                    or ""
                ).casefold()
                hit_text = normalized_text(
                    hit.window_text()
                )
                hit_rect = rect_of(hit)
            except Exception:
                pass

        # If Windows explicitly says this point is on an Image,
        # don't right-click it at all.
        if hit_type == "image":
            log(
                "SOURCE UIA IMAGE REJECT V26 "
                f"point={x},{y} origin={origin!r}"
            )
            continue

        hit_direct = hit_type in {
            "text",
            "document",
            "edit",
        }

        hit_real_text = source_uia_text_looks_real(
            hit_text,
            settings,
        )

        small_real_text = (
            hit_real_text
            and hit_rect is not None
            and hit_rect.height <= 300
        )

        point = (x, y)

        if hit_direct or small_real_text:
            strong.append(point)
        else:
            weak.append(point)

    result = []
    seen = set()

    for point in strong + weak:
        if point in seen:
            continue

        seen.add(point)
        result.append(point)

        if len(result) >= settings[
            "source_probe_uia_max_points"
        ]:
            break

    log(
        "SOURCE UIA TEXT POINTS V26 "
        f"controls={len(candidates)} "
        f"strong={len(strong)} "
        f"weak={len(weak)} "
        f"returned={len(result)} "
        f"first={result[:20]!r}"
    )

    return result


def merge_probe_points(
    *groups: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    result = []
    seen = set()

    for group in groups:
        for point in group:
            key = (
                int(point[0]),
                int(point[1]),
            )

            if key in seen:
                continue

            seen.add(key)
            result.append(key)

    return result


def source_probe_points(
    chat_area: Rect,
    settings: dict[str, Any],
    window=None,
) -> list[tuple[int, int]]:
    """
    V25: deterministic bottom-first probing.

    Do not rank candidates by whiteness/flatness/texture.
    Large photos can contain very flat regions, so visual ranking can push
    image points ahead of real caption/text points.

    Candidate order is ONLY configured Y order, then X order.
    """
    percentages = (
        settings["source_probe_x_percentages"]
        or [6, 10, 14, 18, 22, 26, 30, 34, 38, 42, 46, 50, 54]
    )

    y_offsets = (
        settings["source_probe_y_offsets"]
        or [
            175, 210, 140, 245, 105, 280, 70, 315, 35, 350, 0,
            -35, -70, -105, -140, -175, -210, -245, -280,
        ]
    )

    points = []

    for y_offset in y_offsets:
        y = chat_area.cy + y_offset

        if not (
            chat_area.top + 10
            <= y
            <= chat_area.bottom - 10
        ):
            continue

        for percent in percentages:
            x = int(
                chat_area.left
                + chat_area.width
                * percent
                / 100
            )

            if not (
                chat_area.left + 10
                <= x
                <= chat_area.right - 10
            ):
                continue

            points.append((x, y))

    log(
        "SOURCE PROBE ORDER V25 "
        f"targetY={chat_area.cy} "
        f"candidates={len(points)} "
        f"first={points[:20]!r}"
    )

    return points

def find_source_post_context_point(
    window,
    chat_area: Rect,
    settings: dict[str, Any],
) -> tuple[int, int]:
    """
    V17:
    a probe point is correct iff a right click produces BOTH user-supplied
    AyuGram menu icons: Copy Text and Copy Post Link.
    """
    points = source_probe_points(
        chat_area,
        settings,
    )

    max_attempts = max(
        1,
        settings[
            "source_probe_max_attempts"
        ],
    )

    for attempt, point in enumerate(
        points[:max_attempts],
        start=1,
    ):
        check_index_timeout()
        x, y = point

        log(
            "SOURCE POST PROBE V17 "
            f"attempt={attempt} "
            f"point={x},{y}"
        )

        mouse_click(
            button="right",
            coords=point,
        )

        pair = (
            wait_for_context_icon_pair(
                window,
                point,
                settings,
            )
        )

        if pair is not None:
            log(
                "SOURCE POST POINT V17 SUCCESS "
                f"point={x},{y} "
                f"attempt={attempt} "
                f"textScore={pair['copy_text_score']:.4f} "
                f"linkScore={pair['copy_post_link_score']:.4f}"
            )
        # V24: no extra UI click on failed legacy probe.
            time.sleep(0.08)

            return point
        # V24: no extra UI click on failed legacy probe.
        time.sleep(0.08)

    raise RuntimeError(
        "Source post context point was not found: "
        "after right click the pair of visual icons "
        "Copy Text + Copy Post Link never appeared."
    )

def _find_source_post_copy_payload_v56_legacy(
    window,
    chat_area: Rect,
    settings: dict[str, Any],
    *,
    source_items: list[dict[str, Any]] | None = None,
    reference_text: str = "",
    source_name_hint: str = "",
) -> tuple[
    tuple[int, int],
    str,
    str,
]:
    """
    V26: UIA text-first probing + V25 grid fallback + V24/V23 safety.

    Most important invariant:
    a FAILED candidate probe never produces an extra left-click elsewhere.

    We iterate many white/text/flat candidates. A point is final only if:
      1. its right-click shows BOTH trusted icons;
      2. Copy Post Link from that point returns a Telegram post link;
      3. the link is not already present in scan.db;
      4. Copy Text from the SAME point fills the clipboard.

    V36 intentionally copies the link first so duplicate source posts can be
    classified and skipped before slower text/metadata work.
    """
    raise_if_no_chat_selected(
        window,
        settings,
        stage="source-probe-start",
        visual_fallback=True,
    )

    resolved_source_items = (
        source_items
        if source_items is not None
        else control_items(window)
    )

    text_block_points = source_text_block_probe_points_v40(
        window,
        chat_area,
        settings,
        source_items=resolved_source_items,
        reference_text=reference_text,
    )

    uia_points = source_uia_text_probe_points(
        window,
        chat_area,
        settings,
        source_items=resolved_source_items,
        reference_text=reference_text,
    )

    grid_points = source_probe_points(
        chat_area,
        settings,
        window=window,
    )

    points = merge_probe_points(
        text_block_points,
        uia_points,
        grid_points,
    )
    text_block_point_set = set(text_block_points)
    # Reuse the EXISTING UIA snapshot (no extra tree walk). Used only as a
    # cheap guard on legacy points; the V26/V25 fallback lists are unchanged.
    footer_pane_v41 = detect_source_message_pane_v39(
        window, resolved_source_items, chat_area
    )
    footer_bubbles_v41 = source_message_bubbles_v39(
        resolved_source_items,
        footer_pane_v41,
        settings,
        reference_text=reference_text,
    )

    log(
        "SOURCE PROBE PLAN V40 "
        f"text_blocks={len(text_block_points)} "
        f"uia={len(uia_points)} "
        f"grid={len(grid_points)} "
        f"total={len(points)} "
        f"first={points[:25]!r}"
    )

    # V40 keeps the complete legacy attempt budget after the small visual/UIA
    # prefix, exactly as V39 intended in count, while adding a real time cap so
    # failed primary points cannot consume the whole 55s source-probe window.
    max_attempts = max(
        1,
        settings[
            "source_probe_max_attempts"
        ],
    ) + len(text_block_points)
    text_block_started_at = time.perf_counter()

    # A consistently wrong UI state must not burn the entire 180s index
    # timeout and try hundreds of identical right-clicks. This bounded guard
    # is recoverable (position preserved), not a silent skip.
    no_chat_every = settings["no_chat_check_during_probe_every"]
    v44_consecutive_unknown = 0
    for attempt, point in enumerate(
        points[:max_attempts],
        start=1,
    ):
        check_index_timeout()
        if (
            attempt == 1
            or attempt % no_chat_every == 0
        ):
            raise_if_no_chat_selected(
                window,
                settings,
                stage=(
                    "source-probe-"
                    + str(attempt)
                ),
                visual_fallback=True,
            )

        x, y = point
        text_block_point = point in text_block_point_set

        # Also reject UIA/grid FALLBACK hits on footer chrome: otherwise the
        # original dangerous pixel can be revisited after V40's prefix.
        if any(
            source_interactive_footer_point_v41(point, row["rect"])
            for row in footer_bubbles_v41
        ):
            log(
                "SOURCE FOOTER SKIP V41 "
                f"attempt={attempt} point={x},{y} "
                f"origin={'v40' if text_block_point else 'legacy'}"
            )
            continue

        if text_block_point:
            text_block_elapsed = time.perf_counter() - text_block_started_at
            if text_block_elapsed >= SOURCE_V40_SIMPLE_BUDGET_SECONDS:
                log(
                    "SOURCE TEXT BUDGET V40 "
                    f"elapsed={text_block_elapsed:.3f} "
                    f"budget={SOURCE_V40_SIMPLE_BUDGET_SECONDS:.1f} "
                    f"point={x},{y} action='skip-to-legacy'"
                )
                continue

        log(
            "SOURCE POST PROBE V24 "
            f"attempt={attempt}/{min(len(points), max_attempts)} "
            f"point={x},{y}"
        )

        # Preserve V19 marker for old diagnostics.
        log(
            "SOURCE POST PROBE V19 "
            f"attempt={attempt}/{min(len(points), max_attempts)} "
            f"point={x},{y}"
        )

        if text_block_point:
            log(
                "SOURCE TEXT PROBE V40 "
                f"attempt={attempt} point={x},{y}"
            )

        mouse_click(
            button="right",
            coords=point,
        )

        if text_block_point:
            menu_kind, menu_names = wait_for_source_menu_kind_v40()
            log(
                "SOURCE TEXT MENU V40 "
                f"attempt={attempt} point={x},{y} "
                f"kind={menu_kind!r} names={menu_names[:12]!r}"
            )
            if menu_kind == "unknown" and source_reaction_overlay_visible_v41(
                window, footer_pane_v41, footer_bubbles_v41
            ):
                log(
                    "SOURCE REACTION OVERLAY V41 "
                    f"attempt={attempt} point={x},{y} "
                    "action='controlled-retry' reason='large-heart'"
                )
                # Do NOT send synthetic Esc: ESC is the user's 130/cancel key.
                # Controlled SourcePost retry reopens the current index.
                raise SourcePostProbeFailedError("source_reaction_overlay")
            if menu_kind == "media":
                # The menu itself proves this point is media. Dismiss locally
                # and move to the next text block immediately; do not spend
                # seconds copying a post link and then waiting on Copy Image.
                try:
                    mouse_click(button="left", coords=point)
                except Exception:
                    pass
                time.sleep(0.06)
                log(
                    "SOURCE TEXT MEDIA SKIP V40 "
                    f"attempt={attempt} point={x},{y}"
                )
                continue

        pair = wait_for_context_icon_pair(
            window,
            point,
            settings,
        )

        if pair is None:
            v44_consecutive_unknown += 1
            if (v44_consecutive_unknown >= 2 and
                    "givesharebot" in source_name_hint.casefold().replace(" ", "")):
                log(
                    "V44 SOURCE PROBE NO PROGRESS "
                    f"index={_current_index_text()} "
                    f"last_point={point!r} attempts={attempt} "
                    "action='recoverable_uncertain'"
                )
                save_debug_screenshot(window, _CURRENT_SCAN_INDEX or 0, "probe_no_progress_v44")
                raise SourcePostProbeFailedError("source_context_menu_no_progress")
            # No confirmed menu: NEVER dismiss it by clicking a random point.
            # Check periodically whether a bad click produced the visually
            # recognizable large-heart reaction overlay instead.
            if (
                not text_block_point
                and (attempt <= 9 or attempt % 3 == 0)
                and source_reaction_overlay_visible_v41(
                    window, footer_pane_v41, footer_bubbles_v41
                )
            ):
                log(
                    "SOURCE REACTION OVERLAY V41 "
                    f"attempt={attempt} point={x},{y} "
                    "action='controlled-retry' reason='large-heart'"
                )
                raise SourcePostProbeFailedError("source_reaction_overlay")
            continue

        v44_consecutive_unknown = 0
        log(
            "SOURCE POST ICONS V24 "
            f"attempt={attempt} "
            f"point={x},{y} "
            f"textScore={pair['copy_text_score']:.4f} "
            f"linkScore={pair['copy_post_link_score']:.4f}"
        )

        log(
            "SOURCE POST ICONS V19 "
            f"attempt={attempt} "
            f"point={x},{y} "
            f"textScore={pair['copy_text_score']:.4f} "
            f"linkScore={pair['copy_post_link_score']:.4f}"
        )

        # We KNOW the menu is open here, because both exact icons were found.
        # Close this one menu locally before starting functional Copy Post Link.
        dismiss_context_menu_safe(
            window,
            settings,
            fallback_point=point,
        )

        # V36: Copy Post Link first. The source-post URL is the canonical
        # dedupe identity, so known posts can be skipped before the slower
        # Copy Text / metadata finalization work.
        try:
            source_post_link = copy_via_context_icon(
                window,
                point,
                settings,
                "post_link",
                max_action_attempts=(1 if text_block_point else None),
            )
        except RecoverableScannerUncertainError:
            raise
        except NoChatSelectedError:
            raise
        except Exception as exception:
            raise_if_no_chat_selected(
                window,
                settings,
                stage="copy-post-link-reject",
                visual_fallback=True,
            )

            log(
                "SOURCE POST POINT V36 REJECT "
                f"attempt={attempt} "
                f"point={x},{y} "
                f"stage=CopyPostLink "
                f"reason={exception!r}"
            )
            continue

        if not re.match(
            r"(?i)^(?:https?://)?(?:t|telegram)\.me/",
            source_post_link,
        ):
            log(
                "SOURCE POST POINT V36 REJECT "
                f"attempt={attempt} "
                f"point={x},{y} "
                "stage=LinkValidation "
                f"value={source_post_link!r}"
            )
            continue

        source_post_link = normalize_tme_link(
            source_post_link
        )

        existing_index = find_existing_source_post_index(
            source_post_link,
            current_index=_CURRENT_SCAN_INDEX,
        )
        if existing_index is not None:
            log(
                "EARLY DUPLICATE SOURCE POST V36 index="
                + _current_index_text()
                + " existing_index="
                + str(existing_index)
                + " source_post="
                + repr(source_post_link)
                + " action=SKIP_BEFORE_COPY_TEXT"
            )
            raise DuplicateSourcePostError(
                source_post_link,
                existing_index,
            )

        log(
            "EARLY DEDUPE MISS V36 index="
            + _current_index_text()
            + " source_post="
            + repr(source_post_link)
            + " action=CONTINUE_COPY_TEXT"
        )

        try:
            message_text = copy_via_context_icon(
                window,
                point,
                settings,
                "text",
                max_action_attempts=(1 if text_block_point else None),
            )
        except RecoverableScannerUncertainError:
            raise
        except NoChatSelectedError:
            raise
        except Exception as exception:
            raise_if_no_chat_selected(
                window,
                settings,
                stage="copy-text-reject",
                visual_fallback=True,
            )

            log(
                "SOURCE POST POINT V36 REJECT "
                f"attempt={attempt} "
                f"point={x},{y} "
                f"stage=CopyText "
                f"reason={exception!r}"
            )
            continue

        if not message_text.strip():
            log(
                "SOURCE POST POINT V36 REJECT "
                f"attempt={attempt} "
                f"point={x},{y} "
                "stage=CopyText reason='empty text'"
            )
            continue

        log(
            "SOURCE POST POINT V24 SUCCESS "
            f"attempt={attempt} "
            f"point={x},{y} "
            f"text_len={len(message_text)} "
            f"link={source_post_link!r}"
        )

        log(
            "SOURCE POST POINT V19 SUCCESS "
            f"attempt={attempt} "
            f"point={x},{y} "
            f"text_len={len(message_text)} "
            f"link={source_post_link!r}"
        )

        if text_block_point:
            log(
                "SOURCE TEXT SUCCESS V40 "
                f"attempt={attempt} point={x},{y} "
                f"text_len={len(message_text)} "
                f"link={source_post_link!r}"
            )

        return (
            point,
            message_text,
            source_post_link,
        )

    raise_if_no_chat_selected(
        window,
        settings,
        stage="source-probe-exhausted",
        visual_fallback=True,
    )

    raise RuntimeError(
        "Не удалось найти рабочую точку текста/пузырька исходного поста "
        "после всех кандидатов."
    )

# V57: bounded top-to-bottom visual context probing. No additional UIA
# traversal or from_point() is performed for candidate selection. The existing
# source snapshot is reused ONLY to identify the already-visible source bubble.
SOURCE_V57_VERTICAL_STEP_PX = 24
SOURCE_V57_FOOTER_EXCLUSION_PX = 68
SOURCE_V57_MAX_POINTS = 32


def source_v57_viewer_sidebar_median(rgb: np.ndarray) -> float:
    """Use a broad left-sidebar band, not the burger icon pixel alone."""
    if rgb.ndim != 3 or rgb.shape[2] < 3:
        raise SourcePostProbeFailedError("v57_invalid_screenshot")
    height, width = rgb.shape[:2]
    if height < 200 or width < 450:
        raise SourcePostProbeFailedError("v57_screenshot_too_small")
    band = rgb[
        int(height * 0.20):int(height * 0.74),
        int(width * 0.06):int(width * 0.18),
        :3,
    ]
    if not band.size:
        raise SourcePostProbeFailedError("v57_sidebar_unavailable")
    return float(np.median(band.astype(np.float32).mean(axis=2)))


def source_v57_viewer_is_dark(
    baseline_brightness: float,
    observed_brightness: float,
) -> bool:
    """Relative screenshot comparison also tolerates non-white themes."""
    return (
        baseline_brightness - observed_brightness >= 15.0
        and observed_brightness <= baseline_brightness * 0.68
    )


def source_v57_sidebar_brightness(window) -> float:
    rgb, _rect = screenshot_rgb_and_rect_v40(window)
    return source_v57_viewer_sidebar_median(rgb)


def source_v57_recover_media_viewer(
    window,
    baseline_brightness: float,
    *,
    stage: str,
) -> bool:
    """Close only a PROVEN darkened media overlay by clicking the burger.

    Escape is never synthesized: physical ESC=130 belongs to the user.
    An unsuccessful return fails conservatively and retains the index.
    """
    observed = source_v57_sidebar_brightness(window)
    if not source_v57_viewer_is_dark(baseline_brightness, observed):
        return False
    window_rect = rect_of(window)
    if window_rect is None:
        raise SourcePostProbeFailedError("v57_viewer_rect_unavailable")
    burger = (window_rect.left + 24, window_rect.top + 50)
    log(
        "SOURCE VIEWER V57 darkened "
        f"stage={stage!r} baseline={baseline_brightness:.1f} "
        f"observed={observed:.1f} action='burger-left' "
        f"point={burger!r}"
    )
    mouse_click(button="left", coords=burger)
    sleep_with_index_timeout(0.20)
    restored = source_v57_sidebar_brightness(window)
    if source_v57_viewer_is_dark(baseline_brightness, restored):
        log(
            "SOURCE VIEWER V57 recovery_failed "
            f"stage={stage!r} observed={restored:.1f} "
            "action='recoverable_uncertain'"
        )
        raise SourcePostProbeFailedError("v57_viewer_not_closed")
    log(
        "SOURCE VIEWER V57 restored "
        f"stage={stage!r} observed={restored:.1f}"
    )
    return True


# V58: pinned-message/header exclusion for the V57 source probe only.
# The UIA text "Pinned message" can be absent even while the pinned bar is
# visible (observed on 22088). Never promote an item spanning the header into
# a clickable message just because the text marker was not exposed by UIA.
def source_v58_history_top(window, source_items: list[dict[str, Any]]) -> int:
    window_rect = rect_of(window)
    if window_rect is None:
        raise SourcePostProbeFailedError("v58_window_rect_unavailable")

    # Conservative baseline, relative to the window (not fixed screen Y).
    # This covers Telegram header plus a single pinned preview bar. It is not
    # a guessed message location: only UIA elements entirely below this line
    # may be considered by the existing V57 bubble selection.
    baseline = window_rect.top + max(
        145, min(175, int(window_rect.height * 0.18))
    )
    marker_bottoms = []
    for item in source_items:
        rect = item.get("rect")
        if rect is None:
            continue
        label = normalized_text(item.get("text", "")).casefold()
        if not any(token in label for token in (
            "pinned message", "pinned messages",
            "закрепленное сообщение", "закреплённое сообщение",
            "закрепленные сообщения", "закреплённые сообщения",
        )):
            continue
        # Trust only small actual header elements. A parent holding a post
        # could contain the same words; it must not crop away the whole chat.
        if (
            rect.top < window_rect.top
            or rect.top > window_rect.top + int(window_rect.height * 0.24)
            or rect.height > 110
            or rect.width < 45
        ):
            continue
        marker_bottoms.append(rect.bottom)

    guarded_top = max(baseline, max(marker_bottoms, default=baseline) + 8)
    guarded_top = min(
        guarded_top, window_rect.top + int(window_rect.height * 0.30)
    )
    log(
        "SOURCE HEADER GUARD V58 "
        f"baseline={baseline} marker_count={len(marker_bottoms)} "
        f"history_top={guarded_top}"
    )
    return guarded_top


def source_v59_visual_candidates(rgb: np.ndarray, wr: Rect) -> list[Rect]:
    """Find substantial, isolated white message envelopes below chat chrome.

    Pixel geometry only; never infer a click location from a pinned item.
    Conservative contours intentionally reject multi-message ambiguous views.
    """
    height, width = rgb.shape[:2]
    left = int(width * 0.30)
    top = max(145, min(175, int(height * 0.18))) + 8
    bottom = height - 105
    right = width - 55
    if bottom - top < 180 or right - left < 260:
        return []
    crop = rgb[top:bottom, left:right, :3]
    light = cv2.inRange(crop, np.array([237, 237, 237], dtype=np.uint8),
                        np.array([255, 255, 255], dtype=np.uint8))
    light = cv2.morphologyEx(
        light, cv2.MORPH_CLOSE,
        cv2.getStructuringElement(cv2.MORPH_RECT, (11, 11)),
    )
    contours, _ = cv2.findContours(light, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    candidates: list[Rect] = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        area = float(cv2.contourArea(contour))
        if (w < 215 or h < 135 or w > width * 0.52
                or area < 16000 or area < w*h*0.23):
            continue
        # Exclude any broad pane background; reject left-cropped regions.
        if x <= 5 or x + w >= crop.shape[1] - 5:
            continue
        candidates.append(Rect(wr.left + left + x, wr.top + top + y,
                               wr.left + left + x + w, wr.top + top + y + h))
    return sorted(candidates, key=lambda r: (r.top, r.left))


def source_v59_vision_bubble(
    window, chat_area: Rect, reference_text: str, source_name_hint: str = "",
) -> Rect:
    """CV envelope + OCR identity, with conservative no-guess failure.

    UIA remains available elsewhere in the old navigation, but its candidate
    rectangles are not used for the source-post right-click sweep.
    """
    try:
        import pytesseract
    except ImportError as exc:
        raise SourcePostProbeFailedError("v59_ocr_dependency_missing") from exc
    try:
        # Prefer the project's existing OCR runtime when Tesseract is not on PATH.
        if not shutil.which("tesseract"):
            for ocr_bin in (
                r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
                str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Tesseract-OCR" / "tesseract.exe"),
            ):
                if Path(ocr_bin).is_file():
                    pytesseract.pytesseract.tesseract_cmd = ocr_bin
                    break
        rgb, wr = screenshot_rgb_and_rect_v40(window)
        # V62: direct photo matching does not depend on white bubble detection.
        if _SOURCE_V60_FORWARD_IMAGE is not None:
            direct = source_v62_direct_media_match(_SOURCE_V60_FORWARD_IMAGE, rgb, wr, chat_area)
            if direct is not None:
                return direct
        regions = source_v59_visual_candidates(rgb, wr)
        # V60: strong, unique photo match supersedes a missing/edited OCR
        # reference. Never choose by source-channel name or candidate order.
        if _SOURCE_V60_FORWARD_IMAGE is not None and regions:
            ranking = source_v61_partial_media_scores(
                _SOURCE_V60_FORWARD_IMAGE, rgb, wr, regions
            )
            log(f"SOURCE IMAGE MATCH V60 candidates={len(regions)} ranking={ranking[:5]!r}")
            if ranking:
                best_id, best_score = ranking[0]
                runner_up = ranking[1][1] if len(ranking)>1 else 0.0
                if source_v61_accept_unique_photo(ranking) == best_id:
                    log(f"SOURCE IMAGE MATCH V60 accepted region={best_id} inliers={best_score:.0f}")
                    return regions[best_id]
                log("SOURCE IMAGE MATCH V60 uncertain; falling back to OCR")
        reference_available = len(_source_fast_normalized_text(reference_text)) >= SOURCE_FAST_TEXT_MIN_REFERENCE_CHARS
        expected_name = _source_fast_normalized_text(source_name_hint)
        if not reference_available and not expected_name:
            raise SourcePostProbeFailedError("v59_identity_reference_missing")
        # Channel header is separate from pinned-message preview and is read
        # from pixels only. Used when forwarded-message full text is absent.
        header = rgb[20:min(rgb.shape[0], 72), int(rgb.shape[1]*0.30):int(rgb.shape[1]*0.75)]
        header_text = pytesseract.image_to_string(
            Image.fromarray(header), lang="rus+eng", config="--psm 6"
        ) if header.size else ""
        header_normalized = _source_fast_normalized_text(header_text)
        header_matches = bool(expected_name and (
            expected_name in header_normalized
            or (len(expected_name) >= 6 and
                SequenceMatcher(None, expected_name, header_normalized[:len(expected_name)+12]).ratio() >= 0.57)
        ))
        matches: list[tuple[float, Rect]] = []
        for rect in regions:
            patch = rgb[rect.top-wr.top:rect.bottom-wr.top, rect.left-wr.left:rect.right-wr.left]
            ocr_text = pytesseract.image_to_string(
                Image.fromarray(patch), lang="rus+eng", config="--psm 6"
            )
            score = source_fast_text_similarity(reference_text, ocr_text) if reference_available else 0.0
            # No reference text: require (a) only one substantial message
            # bubble, (b) source channel header confirmed visually, and
            # (c) plausible body text, not just a media-only thumbnail.
            # Source navigation has already verified the channel; the header
            # OCR is diagnostic, not a mandatory transliteration match.
            identity_ok = score >= SOURCE_FAST_TEXT_MIN_SCORE if reference_available else (
                len(regions) == 1 and bool(source_name_hint.strip())
                and len(_source_fast_normalized_text(ocr_text)) >= 40
            )
            if identity_ok:
                matches.append((score, rect))
        log("SOURCE CV OCR V59 "
            f"regions={len(regions)} matches={len(matches)} "
            f"ref_available={reference_available} header_match={header_matches} "
            f"rects={regions[:6]!r}")
        if len(matches) != 1 or (not reference_available and _SOURCE_V60_FORWARD_IMAGE is not None):
            # V61: when a photo fingerprint exists but no text reference was
            # obtained, do not silently trust the only visible white bubble.
            # Search its local neighbors for direct media evidence first.
            # V61: examine a bounded local neighborhood. If no picture matches,
            # keep the current conservative behavior: preserve the index.
            adjacent = source_v61_search_neighbors(window, chat_area)
            if adjacent is not None:
                return adjacent
            raise SourcePostProbeFailedError("v61_neighbor_match_uncertain")
        return matches[0][1]
    except SourcePostProbeFailedError:
        raise
    except Exception as exc:
        log(f"SOURCE CV OCR V59 failed error={exc!r}")
        raise SourcePostProbeFailedError("v59_vision_detection_unavailable") from exc


# V67: preserve the V59/V62 identity-confirmed bubble. Prioritize text-like
# horizontal bands IN that bubble; a single stable X is used for the fallback
# Y sweep. Copy Image never gets four horizontal action-click attempts.
SOURCE_V67_MAX_TEXT_POINTS = 8


def source_v67_menu_kind(
    window, post_point: tuple[int, int], settings: dict[str, Any]
) -> tuple[str, str]:
    """Classify the live menu using its LABELS, not ambiguous icon matches.

    UIA menu names have priority. For custom AyuGram menus not exposed to
    UIA, read the existing context-menu screenshot with Tesseract. Uncertain
    OCR is fail-closed: no Copy Text click is attempted.
    """
    try:
        kind, names = source_menu_kind_v40()
        if kind in {"text", "media"}:
            return kind, "uia:" + repr(names[:8])
    except RecoverableScannerUncertainError:
        raise
    except Exception as exc:
        log(f"SOURCE MENU V67 uia_unavailable error={exc!r}")

    try:
        import pytesseract
        roi, _area = context_menu_roi(window, post_point, settings)
        if roi.size == 0:
            return "unknown", "empty-menu-roi"
        scale = cv2.resize(roi, None, fx=2.0, fy=2.0,
                           interpolation=cv2.INTER_CUBIC)
        ocr = pytesseract.image_to_string(scale, config="--psm 11")
        lowered = normalized_text(ocr).casefold()
        cleaned = re.sub(r"\s+", " ", lowered)
        has_image = bool(re.search(r"\bcopy\s+(?:image|photo)\b", cleaned))
        has_text = bool(re.search(r"\bcopy\s+(?:message\s+)?text\b", cleaned))
        has_link = bool(re.search(r"\bcopy\s+(?:(?:post|message)\s+)?link\b", cleaned))
        if has_image and not has_text:
            return "media", "ocr:copy-image"
        if has_text and has_link and not has_image:
            return "text", "ocr:copy-text+link"
        return "unknown", "ocr:labels-unconfirmed"
    except RecoverableScannerUncertainError:
        raise
    except Exception as exc:
        log(f"SOURCE MENU V67 ocr_unavailable error={exc!r}")
        return "unknown", "ocr-unavailable"


def source_v67_rank_text_points(
    window, bounds: Rect, fallback_points: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Find caption/body bands before the Y sweep, never outside the bubble.

    Reuse V40 light-surface/dark-text segmentation but ONLY for the already
    identity-matched V59 bubble. OCR inside a colorful picture alone is not
    treated as proof of an actionable Telegram text region.
    """
    if not fallback_points:
        return []
    min_y = fallback_points[0][1]
    max_y = bounds.bottom - SOURCE_V57_FOOTER_EXCLUSION_PX
    fixed_x = fallback_points[0][0]
    priority: list[tuple[int, int]] = []
    try:
        rgb, window_rect = screenshot_rgb_and_rect_v40(window)
        region = bounds.clipped(window_rect)
        left = region.left - window_rect.left
        top = region.top - window_rect.top
        crop = rgb[top:top + region.height, left:left + region.width]
        if crop.size == 0:
            raise ValueError("empty source bubble crop")
        for light in _source_v40_light_regions(crop):
            if len(priority) >= SOURCE_V67_MAX_TEXT_POINTS:
                break
            region_rect = Rect(
                region.left + light["x"], region.top + light["y"],
                region.left + light["x"] + light["w"],
                region.top + light["y"] + light["h"],
            )
            if region_rect.bottom <= bounds.top + 84:
                continue  # Source header, not message body.
            sub = crop[light["y"]:light["y"] + light["h"],
                       light["x"]:light["x"] + light["w"]]
            for band in _source_v40_dark_text_bands(sub):
                # Dense paragraphs may be one merged dark band. Probe near
                # the start of that band rather than the bottom/footer.
                y = (region_rect.top + min(25, band["height"] // 4)
                     if band["height"] > 48
                     else region_rect.top + int(band["y"]))
                x = max(region_rect.left + 18,
                        min(fixed_x, region_rect.right - 18))
                point = (x, y)
                if not (min_y <= y <= max_y and bounds.contains_point(x, y)):
                    continue
                if source_interactive_footer_point_v41(point, bounds, region_rect):
                    continue
                if any(abs(y - old_y) < 18 for _, old_y in priority):
                    continue
                priority.append(point)
                if len(priority) >= SOURCE_V67_MAX_TEXT_POINTS:
                    break
    except RecoverableScannerUncertainError:
        raise
    except Exception as exc:
        # Visual text detection is just a prioritized prefix, not a new
        # condition for rejecting an otherwise verified V59 bubble.
        log(f"SOURCE TEXT PRIORITY V67 unavailable error={exc!r}")
    priority.sort(key=lambda p: p[1])
    remainder = [point for point in fallback_points
                 if all(abs(point[1] - text_y) >= 18 for _, text_y in priority)]
    ordered = priority + remainder
    log(f"SOURCE TEXT PRIORITY V67 text_points={len(priority)} "
        f"fallback_points={len(remainder)} first={ordered[:8]!r}")
    return ordered


def source_v57_vertical_points(
    window,
    chat_area: Rect,
    settings: dict[str, Any],
    source_items: list[dict[str, Any]],
    reference_text: str,
    source_name_hint: str = "",
) -> list[tuple[int, int]]:
    """V67: text bands first, then top-to-bottom Y-only fallback.

    No speculative clicks outside the V59/V62 identified source bubble.
    Fixed X for fallback; exceptional text X stays inside a confirmed band.
    """
    bounds = source_v59_vision_bubble(
        window, chat_area, reference_text, source_name_hint
    )
    log(f"SOURCE CV BUBBLE V59 rect={bounds!r}")
    y_start = bounds.top + 24
    y_end = bounds.bottom - SOURCE_V57_FOOTER_EXCLUSION_PX
    x = bounds.left + max(42, min(82, int(bounds.width * 0.18)))
    x = min(bounds.right - 24, x)
    if y_end < y_start or bounds.width < 190:
        log(f"SOURCE PROBE V57 unsafe_bubble rect={bounds!r} "
            "action='recoverable_uncertain'")
        raise SourcePostProbeFailedError("v57_source_bubble_too_small")
    fallback = [
        (x, y) for y in range(
            y_start, y_end + 1, SOURCE_V57_VERTICAL_STEP_PX
        )
    ][:min(SOURCE_V57_MAX_POINTS, max(1, settings["source_probe_max_attempts"]))]
    if not fallback:
        raise SourcePostProbeFailedError("v57_empty_probe_area")
    points = source_v67_rank_text_points(window, bounds, fallback)
    log(f"SOURCE PROBE PLAN V67 bubble={bounds!r} "
        f"step={SOURCE_V57_VERTICAL_STEP_PX} "
        f"footer_exclusion={SOURCE_V57_FOOTER_EXCLUSION_PX} "
        f"points={len(points)} first={points[:6]!r} "
        f"last={points[-1] if points else None!r}")
    return points


def find_source_post_copy_payload(
    window,
    chat_area: Rect,
    settings: dict[str, Any],
    *,
    source_items: list[dict[str, Any]] | None = None,
    reference_text: str = "",
    source_name_hint: str = "",
) -> tuple[tuple[int, int], str, str]:
    """V67 text-first menu validation inside identity-confirmed source bubble.

    Media-only menu means skip this Y. Never try horizontal X offsets.
    Copy Text -> Copy Post Link from same point. Preserve V63 uncertainty.
    """
    raise_if_no_chat_selected(
        window, settings, stage="source-probe-v67-start", visual_fallback=True
    )
    if source_items is None:
        raise SourcePostProbeFailedError("v57_missing_existing_source_items")
    points = source_v57_vertical_points(
        window, chat_area, settings, source_items, reference_text, source_name_hint
    )
    baseline_brightness = source_v57_sidebar_brightness(window)
    for attempt, point in enumerate(points, 1):
        check_index_timeout()
        if source_v57_recover_media_viewer(
            window, baseline_brightness, stage="before-right-click"
        ):
            log(f"SOURCE PROBE V67 viewer_preflight_recovered attempt={attempt}")
        log(f"SOURCE POST PROBE V67 attempt={attempt}/{len(points)} "
            f"point={point!r} button='right'")
        mouse_click(button="right", coords=point)
        kind, evidence = source_v67_menu_kind(window, point, settings)
        log(f"SOURCE MENU V67 attempt={attempt} point={point!r} "
            f"kind={kind} evidence={evidence!r}")
        if kind == "media":
            log(f"SOURCE MEDIA SKIP V67 point={point!r} action='next-y'")
            # Do not left click on media or use synthetic ESC; the next
            # right-click replaces the menu without starting a media viewer.
            continue
        if kind != "text":
            source_v57_recover_media_viewer(
                window, baseline_brightness, stage="menu-not-confirmed"
            )
            continue
        pair = wait_for_context_icon_pair(window, point, settings)
        if pair is None:
            log(f"SOURCE MENU V67 text-labels-valid icon-pair-missing "
                f"point={point!r} action='next-y'")
            continue
        dismiss_context_menu_safe(window, settings, fallback_point=point)
        if source_v57_recover_media_viewer(
            window, baseline_brightness, stage="after-menu-dismiss"
        ):
            continue
        try:
            # Exactly one initial action and at most one retry on the SAME
            # verified row, not four horizontal offsets.
            message_text = copy_via_context_icon(
                window, point, settings, "text",
                offsets_x_override=(0, 0), require_v67_text_menu=True
            )
        except (RecoverableScannerUncertainError, NoChatSelectedError):
            raise
        except Exception as exception:
            log(f"SOURCE POST POINT V67 REJECT attempt={attempt} "
                f"stage='CopyText' error={exception!r}")
            continue
        if not message_text.strip():
            log(f"SOURCE POST POINT V67 REJECT attempt={attempt} "
                "stage='CopyText' reason='empty_text'")
            continue
        try:
            source_post_link = copy_via_context_icon(
                window, point, settings, "post_link",
                offsets_x_override=(0,), require_v67_text_menu=True
            )
        except (RecoverableScannerUncertainError, NoChatSelectedError):
            raise
        except Exception as exception:
            log(f"SOURCE POST POINT V67 REJECT attempt={attempt} "
                f"stage='CopyPostLink' error={exception!r}")
            continue
        if not re.match(
            r"(?i)^(?:https?://)?(?:t|telegram)\.me/",
            source_post_link,
        ):
            log(f"SOURCE POST POINT V67 REJECT attempt={attempt} "
                f"stage='LinkValidation' value={source_post_link[:140]!r}")
            continue
        source_post_link = normalize_tme_link(source_post_link)
        existing_index = find_existing_source_post_index(
            source_post_link, current_index=_CURRENT_SCAN_INDEX
        )
        if existing_index is not None:
            raise DuplicateSourcePostError(source_post_link, existing_index)
        log(f"SOURCE POST POINT V67 SUCCESS attempt={attempt} "
            f"point={point!r} link={source_post_link!r} "
            f"text_len={len(message_text)}")
        # Keep the older diagnostic success marker for downstream traces.
        log(f"SOURCE POST POINT V57 SUCCESS attempt={attempt} "
            f"point={point!r} link={source_post_link!r} "
            f"text_len={len(message_text)}")
        return point, message_text, source_post_link
    log("SOURCE PROBE V67 exhausted action='recoverable_uncertain'")
    raise SourcePostProbeFailedError("v67_text_y_probe_exhausted")


def _v44_giveshare_bot_profile_visible(
    source_name: str,
    source_items: list[dict[str, Any]],
    window,
) -> bool:
    """Only classify a confirmed GiveShareBot PROFILE, not sidebar text.

    The 21620 trace has a forwarded-from GiveShareBot label and the
    characteristic Telegram bot profile actions.  A bot name alone must
    never be sufficient to skip a potentially valid forwarded post.
    """
    if "givesharebot" not in source_name.casefold().replace(" ", ""):
        return False
    rect = rect_of(window)
    if rect is None:
        return False
    center_min_x = rect.left + int(rect.width * 0.42)
    visible_right: list[str] = []
    for item in source_items:
        item_rect = item.get("rect")
        if item_rect is None or item_rect.right <= center_min_x:
            continue
        value = normalized_text(str(item.get("text") or "")).casefold()
        if value:
            visible_right.append(value)
    joined = " ".join(visible_right)
    return (
        "add to group or channel" in joined
        and "this bot is able to manage" in joined
    )


def _v44_save_manual_review(index: int, source_name: str, text: str, chat_id: str) -> None:
    """Durably retain an unprocessable forwarded bot post for manual review.

    Do not advance the scanner unless this append is successful. The record
    is outside Data so Reset Data cannot silently destroy it.
    """
    path = ROOT / "Runtime" / "scanner_manual_review.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "schema_version": 1,
        "reason": "confirmed_givesharebot_profile_no_source_post",
        "index": index,
        "scan_link": "https://t.me/c/" + str(chat_id) + "/" + str(index),
        "source_name": source_name,
        "forwarded_text_excerpt": text[:2400],
        "recorded_at": now_iso(),
    }
    # A retry after a process crash should not create duplicate review rows.
    if path.exists():
        with path.open("r", encoding="utf-8") as stream:
            for line in stream:
                try:
                    prior = json.loads(line)
                    if prior.get("index") == index and prior.get("reason") == record["reason"]:
                        log(f"V44 MANUAL REVIEW already recorded index={index}")
                        return
                except (ValueError, TypeError):
                    continue
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    log(f"V44 MANUAL REVIEW PENDING index={index} path={path}")


def capture_source_post(
    settings: dict[str, Any],
    ayugram,
    index: int,
    probe_attempt: int | None = None,
    probe_max_attempts: int | None = None,
) -> dict[str, Any]:
    global _CURRENT_SOURCE_POST_PROBE_STARTED_AT
    global _CURRENT_SOURCE_POST_PROBE_DEADLINE
    global _CURRENT_SOURCE_POST_PROBE_ATTEMPT
    global _CURRENT_SOURCE_POST_PROBE_MAX_ATTEMPTS

    (
        chat_area,
        target_forward_block,
        forwarded_item,
        _original_items,
    ) = target_forwarded_from_center(
        ayugram,
        settings,
    )

    # UNSUPPORTED MESSAGE SKIP V35: before any source navigation/probe.
    raise_if_unsupported_target_v35(
        forwarded_item,
        target_forward_block,
        chat_area,
        index,
    )

    global _SOURCE_V60_FORWARD_IMAGE
    _SOURCE_V60_FORWARD_IMAGE = None  # Never reuse another index fingerprint.

    source_reference_text = source_reference_text_from_forwarded_block(
        target_forward_block,
        forwarded_item,
        settings,
    )

    if is_special_telegram_giveaway_target(
        forwarded_item
    ):
        detected_name = source_name_from_forwarded(
            forwarded_item.get("text", "")
        )
        log(
            "SPECIAL GIVEAWAY DETECTED V27 "
            f"index={index} "
            "method='target-source-name' "
            f"source_name={detected_name!r}"
        )
        raise SpecialTelegramGiveawayError(
            "Telegram Giveaway Prizes service card"
        )

    source_channel_name, _ = (
        click_forward_anchor_source(
            forwarded_item,
            target_forward_block,
            settings,
            window=ayugram,
            chat_area=chat_area,
        )
    )

    # UNSUPPORTED MESSAGE SKIP V35: name derives from the selected item.
    if is_unsupported_ayugram_message(source_channel_name):
        raise UnsupportedMessageError(
            "AyuGram unsupported placeholder in selected source name"
        )

    sleep_with_index_timeout(
        settings[
            "forward_delay"
        ]
    )

    raise_if_no_chat_selected(
        ayugram,
        settings,
        stage="after-source-transition",
        visual_fallback=True,
    )

    try:
        ayugram.set_focus()
    except Exception:
        pass

    sleep_with_index_timeout(0.35)

    source_items = control_items(
        ayugram,
        stage='source-after-transition',
        budget_seconds=SOURCE_UIA_READ_BUDGET_SECONDS_V56,
    )

    source_chat_area = (
        detect_chat_area(
            ayugram,
            settings,
            source_items,
        )
    )

    if special_telegram_giveaway_source_visible(
        ayugram,
        source_chat_area,
        source_channel_name,
    ):
        raise SpecialTelegramGiveawayError(
            "Telegram Giveaway Prizes service card"
        )

    # V44: the GiveShareBot-forwarded 21620 opens a BOT PROFILE rather
    # than a source post. Prove this by two profile-only UIA strings before
    # classifying. Preserve the message for manual review; do not fabricate
    # a source link or treat the giveaway as successfully processed.
    if _v44_giveshare_bot_profile_visible(source_channel_name, source_items, ayugram):
        save_debug_screenshot(ayugram, index, "givesharebot_profile_v44")
        _v44_save_manual_review(
            index,
            source_channel_name,
            str(forwarded_item.get("text") or ""),
            str(settings["chat_id"]),
        )
        raise UnsupportedMessageError(
            "V44 manual_review_pending: confirmed GiveShareBot profile"
        )

    # V19:
    # do NOT stop at the first point that merely opens a Telegram menu.
    # Keep searching until Copy Text and Copy Post Link BOTH work from the
    # same point. This naturally rejects media/image-only points.
    previous_probe_started_at = _CURRENT_SOURCE_POST_PROBE_STARTED_AT
    previous_probe_deadline = _CURRENT_SOURCE_POST_PROBE_DEADLINE
    previous_probe_attempt = _CURRENT_SOURCE_POST_PROBE_ATTEMPT
    previous_probe_max_attempts = _CURRENT_SOURCE_POST_PROBE_MAX_ATTEMPTS

    if probe_attempt is not None:
        _CURRENT_SOURCE_POST_PROBE_STARTED_AT = time.perf_counter()
        _CURRENT_SOURCE_POST_PROBE_DEADLINE = (
            _CURRENT_SOURCE_POST_PROBE_STARTED_AT
            + SOURCE_POST_PROBE_ATTEMPT_TIMEOUT_SECONDS
        )
        _CURRENT_SOURCE_POST_PROBE_ATTEMPT = probe_attempt
        _CURRENT_SOURCE_POST_PROBE_MAX_ATTEMPTS = probe_max_attempts

    try:
        (
            context_point,
            message_text,
            source_post_link,
        ) = find_source_post_copy_payload(
            ayugram,
            source_chat_area,
            settings,
            source_items=source_items,
            reference_text=source_reference_text,
            source_name_hint=source_channel_name,
        )
    except SourcePostProbeFailedError:
        raise
    except DuplicateSourcePostError:
        raise
    except RuntimeError as exception:
        if probe_attempt is not None:
            raise SourcePostProbeFailedError(
                "source_post_probe_failed"
            ) from exception
        raise
    finally:
        _CURRENT_SOURCE_POST_PROBE_STARTED_AT = previous_probe_started_at
        _CURRENT_SOURCE_POST_PROBE_DEADLINE = previous_probe_deadline
        _CURRENT_SOURCE_POST_PROBE_ATTEMPT = previous_probe_attempt
        _CURRENT_SOURCE_POST_PROBE_MAX_ATTEMPTS = previous_probe_max_attempts

    # UNSUPPORTED MESSAGE SKIP V35: never publish a placeholder as
    # a real source post. If it was NOT present in the selected forwarded
    # item, the copied source post's identity is not sufficiently proven to
    # skip the current index; preserve uncertain instead of skipping a neighbour.
    if is_unsupported_ayugram_message(message_text):
        if is_unsupported_ayugram_message(forwarded_item.get("text", "")):
            raise UnsupportedMessageError(
                "AyuGram unsupported placeholder in confirmed copied source"
            )
        raise RuntimeError(
            "Copied source contains AyuGram unsupported placeholder, but "
            "the selected forwarded item did not; target identity uncertain."
        )

    latch_index_payload_success(
        source_post_link,
        message_text,
    )

    log(
        "SOURCE COPY TEXT V19 "
        f"point={context_point[0]},{context_point[1]} "
        f"text_len={len(message_text)}"
    )

    log(
        "SOURCE COPY POST LINK V19 "
        f"point={context_point[0]},{context_point[1]} "
        f"link={source_post_link!r}"
    )

    window_rect = rect_of(
        ayugram
    )

    if window_rect is None:
        raise RuntimeError(
            "Не удалось определить окно AyuGram после перехода."
        )

    source_items = control_items(
        ayugram
    )

    source_channel_link = (
        find_source_channel_link(
            source_items,
            window_rect,
            source_post_link,
        )
    )

    if not source_channel_link:
        raise RuntimeError(
            "Не удалось найти Source Channel Link "
            "по t.me/... и не удалось вывести его из Post Link."
        )

    return {
        "index": index,
        "scan_link": (
            "https://t.me/c/"
            + settings[
                "chat_id"
            ]
            + "/"
            + str(index)
        ),
        "text": message_text,
        "source_channel_name": (
            source_channel_name
        ),
        "source_channel_link": (
            source_channel_link
        ),
        "source_post_link": (
            source_post_link
        ),
        "captured_at": now_iso(),
        # Helper-only in-memory metadata. It is not written into the original CSV.
        "_helper_forward_point": context_point,
    }

def source_post_dedupe_key(
    value: str | None,
) -> str:
    """
    V21 canonical identity for a Telegram source post.
    """
    if not value:
        return ""

    key = value.strip()

    if not key:
        return ""

    key = re.sub(
        r"(?i)^http://",
        "https://",
        key,
    )

    key = re.sub(
        r"(?i)^https://telegram\.me/",
        "https://t.me/",
        key,
    )

    if re.match(
        r"(?i)^t\.me/",
        key,
    ):
        key = "https://" + key

    key = key.split(
        "#",
        1,
    )[0]

    key = key.split(
        "?",
        1,
    )[0]

    key = key.rstrip("/")

    return key.casefold()


def find_existing_source_post_index(
    source_post_link: str,
    *,
    current_index: int | None = None,
) -> int | None:
    """Return an already-scanned index for this canonical source post."""
    source_key = source_post_dedupe_key(source_post_link)
    if not source_key:
        return None

    with sqlite3.connect(SCAN_DB) as connection:
        if current_index is None:
            row = connection.execute(
                """
                SELECT scan_index
                FROM scanned_posts
                WHERE source_post_key = ?
                ORDER BY scan_index
                LIMIT 1
                """,
                (source_key,),
            ).fetchone()
        else:
            row = connection.execute(
                """
                SELECT scan_index
                FROM scanned_posts
                WHERE source_post_key = ?
                  AND scan_index <> ?
                ORDER BY scan_index
                LIMIT 1
                """,
                (source_key, int(current_index)),
            ).fetchone()

    return int(row[0]) if row is not None else None


def migrate_source_post_dedupe(
    connection: sqlite3.Connection,
) -> None:
    """
    Add canonical source_post_key to old DBs and remove existing duplicates.
    Keep the smallest scan_index (first occurrence in the scanned chat).
    """
    existing_columns = {
        row[1]
        for row in connection.execute(
            "PRAGMA table_info(scanned_posts)"
        ).fetchall()
    }

    if "source_post_key" not in existing_columns:
        connection.execute(
            "ALTER TABLE scanned_posts "
            "ADD COLUMN source_post_key TEXT"
        )

    rows = connection.execute(
        """
        SELECT
            scan_index,
            source_post_link
        FROM scanned_posts
        ORDER BY scan_index
        """
    ).fetchall()

    first_index_by_key: dict[str, int] = {}
    duplicate_indices: list[int] = []

    for scan_index, source_post_link in rows:
        key = source_post_dedupe_key(
            source_post_link
        )

        connection.execute(
            """
            UPDATE scanned_posts
            SET source_post_key = ?
            WHERE scan_index = ?
            """,
            (
                key or None,
                scan_index,
            ),
        )

        if not key:
            continue

        if key in first_index_by_key:
            duplicate_indices.append(
                scan_index
            )
        else:
            first_index_by_key[
                key
            ] = scan_index

    if duplicate_indices:
        connection.executemany(
            """
            DELETE FROM scanned_posts
            WHERE scan_index = ?
            """,
            [
                (scan_index,)
                for scan_index
                in duplicate_indices
            ],
        )

        log(
            "DEDUP MIGRATION V21 removed="
            + str(
                len(
                    duplicate_indices
                )
            )
            + " indices="
            + repr(
                duplicate_indices
            )
        )

    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS
            idx_scanned_posts_source_post_key
        ON scanned_posts(source_post_key)
        WHERE
            source_post_key IS NOT NULL
            AND source_post_key <> ''
        """
    )


def init_scan_db() -> None:
    DATA_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    with sqlite3.connect(
        SCAN_DB
    ) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS scanned_posts (
                scan_index INTEGER PRIMARY KEY,
                scan_link TEXT NOT NULL,
                message_text TEXT,
                source_channel_name TEXT,
                source_channel_link TEXT,
                source_post_link TEXT,
                source_post_key TEXT,
                captured_at TEXT NOT NULL,
                forward_status TEXT
            )
            """
        )

        existing = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(scanned_posts)"
            ).fetchall()
        }

        required = {
            "source_channel_name": "TEXT",
            "source_channel_link": "TEXT",
            "source_post_link": "TEXT",
            "source_post_key": "TEXT",
            "forward_status": "TEXT",
        }

        for name, sql_type in required.items():
            if name not in existing:
                connection.execute(
                    f"ALTER TABLE scanned_posts "
                    f"ADD COLUMN {name} {sql_type}"
                )

        migrate_source_post_dedupe(
            connection
        )

def save_scan_record(
    record: dict[str, Any],
) -> bool:
    source_key = source_post_dedupe_key(
        record[
            "source_post_link"
        ]
    )

    with sqlite3.connect(
        SCAN_DB
    ) as connection:
        if source_key:
            duplicate = connection.execute(
                """
                SELECT scan_index
                FROM scanned_posts
                WHERE source_post_key = ?
                  AND scan_index <> ?
                ORDER BY scan_index
                LIMIT 1
                """,
                (
                    source_key,
                    record["index"],
                ),
            ).fetchone()

            if duplicate is not None:
                log(
                    "DUPLICATE SOURCE POST V21 "
                    f"index={record['index']} "
                    f"existing_index={duplicate[0]} "
                    f"source_post={record['source_post_link']!r}"
                )

                return False

        connection.execute(
            """
            INSERT INTO scanned_posts (
                scan_index,
                scan_link,
                message_text,
                source_channel_name,
                source_channel_link,
                source_post_link,
                source_post_key,
                captured_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scan_index)
            DO UPDATE SET
                scan_link = excluded.scan_link,
                message_text = excluded.message_text,
                source_channel_name = excluded.source_channel_name,
                source_channel_link = excluded.source_channel_link,
                source_post_link = excluded.source_post_link,
                source_post_key = excluded.source_post_key,
                captured_at = excluded.captured_at
            """,
            (
                record["index"],
                record["scan_link"],
                record["text"],
                record[
                    "source_channel_name"
                ],
                record[
                    "source_channel_link"
                ],
                record[
                    "source_post_link"
                ],
                source_key or None,
                record["captured_at"],
            ),
        )

    return True

def helper_get_forward_status(index: int) -> str | None:
    """Persistent guard against re-forward after a restart at the same index."""
    with sqlite3.connect(SCAN_DB) as con:
        row = con.execute(
            "SELECT forward_status FROM scanned_posts WHERE scan_index=?",
            (int(index),),
        ).fetchone()
    return None if row is None else row[0]


def helper_set_forward_status(index: int, status: str) -> None:
    """One nullable field in existing scan.db; no additional delivery DB."""
    if status not in {"sent", "failed", "unknown"}:
        raise ValueError(f"Invalid forward status: {status}")
    with sqlite3.connect(SCAN_DB) as con:
        con.execute(
            "UPDATE scanned_posts SET forward_status=? WHERE scan_index=?",
            (status, int(index)),
        )


def helper_load_recipient() -> str:
    path = ROOT / "Input" / "name_of_channel.txt"
    if not path.is_file():
        raise RuntimeError(f"Helper recipient file missing: {path}")
    values = [line.strip() for line in path.read_text(encoding="utf-8-sig").splitlines()
              if line.strip()]
    if len(values) != 1 or values[0] == "REPLACE_WITH_EXACT_CHAT_NAME":
        raise RuntimeError("Input/name_of_channel.txt must contain exactly one real chat name")
    return values[0]


def _full_pipeline_enabled() -> bool:
    return os.environ.get("GIVEAWAY_FULL_PIPELINE_MODE", "").strip() == "1"


def _full_pipeline_target_count() -> int:
    raw = os.environ.get("GIVEAWAY_FULL_PIPELINE_LIMIT", "").strip()
    try:
        return max(1, int(raw))
    except ValueError:
        return 20


def _full_pipeline_scope_path() -> Path:
    raw = os.environ.get("GIVEAWAY_FULL_PIPELINE_SCOPE_PATH", "").strip()
    if raw:
        path = Path(raw)
        return path if path.is_absolute() else ROOT / path
    return ROOT / "Runtime" / "full_pipeline_20_scope.json"


def _write_full_pipeline_scope(
    path: Path,
    *,
    target_count: int,
    created_at_msk: str,
    records: list[dict[str, Any]],
    stop_reason: str = "running",
    scan_complete: bool = False,
    resume_index: int | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": FULL_PIPELINE_SCHEMA_VERSION,
        "target_count": target_count,
        "created_at_msk": created_at_msk,
        "stop_reason": stop_reason,
        "scan_complete": bool(scan_complete),
        "resume_index": resume_index,
        "records": records,
    }
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temp.replace(path)


def _full_pipeline_scope_record(record: dict[str, Any]) -> dict[str, Any]:
    source_post_link = str(record.get("source_post_link") or "")
    return {
        "scan_index": int(record["index"]),
        "source_post_link": source_post_link,
        "source_post_key": source_post_dedupe_key(source_post_link),
    }

def rebuild_messages_csv(
    csv_path: Path,
) -> None:
    csv_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    with sqlite3.connect(
        SCAN_DB
    ) as connection:
        connection.row_factory = (
            sqlite3.Row
        )

        rows = connection.execute(
            """
            SELECT
                scan_index,
                scan_link,
                message_text,
                source_channel_name,
                source_channel_link,
                source_post_link,
                captured_at
            FROM scanned_posts
            ORDER BY scan_index
            """
        ).fetchall()

    seen_source_posts: set[str] = set()
    unique_rows = []

    for row in rows:
        key = source_post_dedupe_key(
            row[
                "source_post_link"
            ]
        )

        if (
            key
            and key
            in seen_source_posts
        ):
            log(
                "CSV DEDUP V21 skip_index="
                + str(
                    row[
                        "scan_index"
                    ]
                )
                + " source_post="
                + repr(
                    row[
                        "source_post_link"
                    ]
                )
            )
            continue

        if key:
            seen_source_posts.add(
                key
            )

        unique_rows.append(
            row
        )

    with csv_path.open(
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as stream:
        writer = csv.writer(
            stream
        )

        writer.writerow(
            [
                "Index",
                "Scan Link",
                "Text",
                "Source Channel Name",
                "Source Channel Link",
                "Source Post Link",
                "Captured At",
            ]
        )

        for row in unique_rows:
            writer.writerow(
                [
                    row["scan_index"],
                    row["scan_link"],
                    row["message_text"]
                    or "",
                    row[
                        "source_channel_name"
                    ]
                    or "",
                    row[
                        "source_channel_link"
                    ]
                    or "",
                    row[
                        "source_post_link"
                    ]
                    or "",
                    row["captured_at"],
                ]
            )


def reopen_current_index_for_source_probe_retry(
    settings: dict[str, Any],
    edge_window,
    ayugram,
    index: int,
    scan_link: str,
) -> None:
    if settings["open_in_edge"]:
        navigate_edge(
            edge_window,
            scan_link,
            settings["edge_delay"],
        )
    check_index_timeout()

    # Deep-link navigation has no mouse-click location; never invent one.
    log(f"V66 NAVIGATION index={index} method=tg_privatepost")
    open_message_in_ayugram(
        settings,
        index,
    )
    check_index_timeout()

    if watch_missing_message_toast_v31(
        ayugram,
        settings,
        settings["ayugram_delay"],
    ):
        log(
            "MISSING index="
            + str(index)
            + " method='visual-toast-v31'"
        )
        raise SourcePostProbeFailedError(
            "source_post_probe_failed"
        )

    try:
        ayugram.set_focus()
    except Exception:
        pass
    check_index_timeout()

    sleep_with_index_timeout(
        settings["settle_delay"]
    )

    if no_chat_selected_visible(
        ayugram,
        settings,
        visual_fallback=True,
    ):
        log(
            "SKIP_NO_CHAT V23 index="
            + str(index)
            + " stage='after-open-index'"
        )
        raise SourcePostProbeFailedError(
            "source_post_probe_failed"
        )

    if wait_for_missing_text(
        ayugram,
        settings[
            "missing_timeout"
        ],
    ):
        log(
            "MISSING index="
            + str(index)
        )
        raise SourcePostProbeFailedError(
            "source_post_probe_failed"
        )

    check_index_timeout()


def capture_source_post_with_controlled_retry(
    settings: dict[str, Any],
    edge_window,
    ayugram,
    index: int,
    scan_link: str,
) -> dict[str, Any]:
    max_attempts = SOURCE_POST_PROBE_MAX_ATTEMPTS

    for attempt in range(1, max_attempts + 1):
        if attempt > 1:
            log(
                "SOURCE_POST_PROBE RETRY index="
                + str(index)
                + " attempt="
                + str(attempt)
                + "/"
                + str(max_attempts)
            )

        log(
            "SOURCE_POST_PROBE START index="
            + str(index)
            + " attempt="
            + str(attempt)
            + "/"
            + str(max_attempts)
        )

        try:
            if attempt > 1:
                reopen_current_index_for_source_probe_retry(
                    settings,
                    edge_window,
                    ayugram,
                    index,
                    scan_link,
                )

            record = capture_source_post(
                settings,
                ayugram,
                index,
                probe_attempt=attempt,
                probe_max_attempts=max_attempts,
            )
        except SourcePostProbeFailedError as exception:
            log(
                "SOURCE_POST_PROBE FAILED index="
                + str(index)
                + " attempt="
                + str(attempt)
                + "/"
                + str(max_attempts)
                + " error="
                + repr(exception)
            )

            if attempt >= max_attempts:
                log(
                    "SOURCE_POST_PROBE EXHAUSTED index="
                    + str(index)
                    + " attempts="
                    + str(max_attempts)
                )
                raise

            continue
        except RecoverableScannerUncertainError as exception:
            log(
                "SOURCE_POST_PROBE ERROR index="
                + str(index)
                + " attempt="
                + str(attempt)
                + "/"
                + str(max_attempts)
                + " error="
                + repr(exception)
            )
            raise
        except (
            DuplicateSourcePostError,
            UnsupportedMessageError,
            ShortNonForwardReplyError,
            NoForwardedFromError,
            HiddenSourceError,
            NoChatSelectedError,
            SpecialTelegramGiveawayError,
            SourceInaccessibleError,
        ):
            raise
        except Exception as exception:
            log(
                "SOURCE_POST_PROBE ERROR index="
                + str(index)
                + " attempt="
                + str(attempt)
                + "/"
                + str(max_attempts)
                + " error="
                + repr(exception)
            )
            raise

        log(
            "SOURCE_POST_PROBE SUCCESS index="
            + str(index)
            + " attempt="
            + str(attempt)
            + "/"
            + str(max_attempts)
        )
        return record

    raise SourcePostProbeFailedError("source_post_probe_failed")


def _scan_one_inner(
    settings: dict[str, Any],
    edge_window,
    ayugram,
    index: int,
) -> tuple[
    str,
    dict[str, Any] | None,
]:
    scan_link = (
        "https://t.me/c/"
        + settings["chat_id"]
        + "/"
        + str(index)
    )

    log(
        "CHECK index="
        + str(index)
        + " "
        + scan_link
    )

    # Prevent an old persistent "Message does not exist" toast from being
    # attributed to the new index before its navigation even starts.
    ensure_no_stale_missing_toast_v48(ayugram, settings)

    if settings["open_in_edge"]:
        navigate_edge(
            edge_window,
            scan_link,
            settings["edge_delay"],
        )
    check_index_timeout()

    open_message_in_ayugram(
        settings,
        index,
    )
    check_index_timeout()

    # V31: watch the transient missing-message toast DURING the old
    # AyuGramOpenDelayMs wait.  If found, stop before Forwarded-from/source
    # probing so a stale last message cannot masquerade as this index.
    if watch_missing_message_toast_v31(
        ayugram,
        settings,
        settings["ayugram_delay"],
    ):
        log(
            "MISSING index="
            + str(index)
            + " method='visual-toast-v31'"
        )

        return (
            "missing",
            None,
        )

    try:
        ayugram.set_focus()
    except Exception:
        pass
    check_index_timeout()

    # Required 0.5–1 s settling after Telegram finishes scrolling.
    sleep_with_index_timeout(
        settings["settle_delay"]
    )

    if no_chat_selected_visible(
        ayugram,
        settings,
        visual_fallback=True,
    ):
        log(
            "SKIP_NO_CHAT V23 index="
            + str(index)
            + " stage='after-open-index'"
        )

        return (
            "skip_no_chat",
            None,
        )

    if wait_for_missing_text(
        ayugram,
        settings[
            "missing_timeout"
        ],
    ):
        log(
            "MISSING index="
            + str(index)
        )

        return (
            "missing",
            None,
        )
    check_index_timeout()

    try:
        record = capture_source_post_with_controlled_retry(
            settings,
            edge_window,
            ayugram,
            index,
            scan_link,
        )

        log(
            "FOUND index="
            + str(index)
            + " text_len="
            + str(
                len(record["text"])
            )
            + " source_name="
            + repr(
                record[
                    "source_channel_name"
                ]
            )
            + " source_post="
            + repr(
                record[
                    "source_post_link"
                ]
            )
        )

        return (
            "found",
            record,
        )

    except DuplicateSourcePostError as exception:
        log(
            "SKIP_DUPLICATE_SOURCE V36 index="
            + str(index)
            + " existing_index="
            + str(exception.existing_index)
            + " source_post="
            + repr(exception.source_post_link)
        )
        return (
            "skip_duplicate_source",
            None,
        )

    except UnsupportedMessageError as exception:
        log(
            "SKIP_UNSUPPORTED_MESSAGE V35 index="
            + str(index)
            + " reason="
            + repr(exception)
        )
        try:
            save_debug_screenshot(
                ayugram,
                index,
                "unsupported_message",
            )
        except Exception as diagnostic_error:
            log(
                "UNSUPPORTED MESSAGE V35 screenshot failed "
                + repr(diagnostic_error)
            )
        return (
            "skip_unsupported_message",
            None,
        )

    except ShortNonForwardReplyError as exception:
        log(
            "SKIP_SHORT_NONFORWARD V34 index="
            + str(index)
            + " reason="
            + repr(exception)
        )

        return (
            "skip_short_nonforward",
            None,
        )

    except NoForwardedFromError as exception:
        log(
            "SKIP_NO_FORWARD V21 index="
            + str(index)
            + " reason="
            + repr(exception)
        )

        return (
            "skip_no_forward",
            None,
        )

    except HiddenSourceError as exception:
        log(
            "SKIP_HIDDEN_SOURCE V22 index="
            + str(index)
            + " reason="
            + repr(exception)
        )

        return (
            "skip_hidden_source",
            None,
        )

    except NoChatSelectedError as exception:
        log(
            "SKIP_NO_CHAT V23 index="
            + str(index)
            + " reason="
            + repr(exception)
        )

        return (
            "skip_no_chat",
            None,
        )

    except SpecialTelegramGiveawayError as exception:
        log(
            "SKIP_SPECIAL_GIVEAWAY V27 index="
            + str(index)
            + " reason="
            + repr(exception)
        )

        return (
            "skip_special_giveaway",
            None,
        )

    except SourceInaccessibleError as exception:
        log(
            "SKIP_SOURCE_INACCESSIBLE V28 index="
            + str(index)
            + " reason="
            + repr(exception)
        )

        return (
            "skip_source_inaccessible",
            None,
        )

    except RecoverableScannerUncertainError:
        raise

    except Exception as exception:
        save_debug_screenshot(
            ayugram,
            index,
            "uncertain",
        )

        log(
            "UNCERTAIN index="
            + str(index)
            + " reason="
            + repr(exception)
        )

        return (
            "uncertain",
            None,
        )


def scan_one(
    settings: dict[str, Any],
    edge_window,
    ayugram,
    index: int,
) -> tuple[
    str,
    dict[str, Any] | None,
]:
    global _CURRENT_SCAN_INDEX
    global _LAST_SCAN_UNCERTAIN_REASON_V63
    _LAST_SCAN_UNCERTAIN_REASON_V63 = ""
    global _CURRENT_INDEX_STARTED_AT
    global _CURRENT_INDEX_DEADLINE
    global _CURRENT_SOURCE_POST_PROBE_STARTED_AT
    global _CURRENT_SOURCE_POST_PROBE_DEADLINE
    global _CURRENT_SOURCE_POST_PROBE_ATTEMPT
    global _CURRENT_SOURCE_POST_PROBE_MAX_ATTEMPTS

    _CURRENT_SCAN_INDEX = int(index)
    _CURRENT_INDEX_STARTED_AT = time.perf_counter()
    _CURRENT_INDEX_DEADLINE = _CURRENT_INDEX_STARTED_AT + INDEX_TIMEOUT_SECONDS

    log(
        "INDEX START index="
        + str(index)
        + " timeout_seconds="
        + f"{INDEX_TIMEOUT_SECONDS:.1f}"
    )

    try:
        return _scan_one_inner(
            settings,
            edge_window,
            ayugram,
            index,
        )
    except RecoverableScannerUncertainError as exception:
        reason = getattr(exception, "reason", "recoverable_uncertain")
        _LAST_SCAN_UNCERTAIN_REASON_V63 = str(reason)
        log(
            "UNCERTAIN index="
            + str(index)
            + " reason="
            + str(reason)
        )
        v66_write_error_report(index, str(reason))
        return (
            "recoverable_uncertain",
            None,
        )
    finally:
        _CURRENT_SCAN_INDEX = None
        _CURRENT_INDEX_STARTED_AT = None
        _CURRENT_INDEX_DEADLINE = None
        _CURRENT_SOURCE_POST_PROBE_STARTED_AT = None
        _CURRENT_SOURCE_POST_PROBE_DEADLINE = None
        _CURRENT_SOURCE_POST_PROBE_ATTEMPT = None
        _CURRENT_SOURCE_POST_PROBE_MAX_ATTEMPTS = None


def init_deferred_db_v63() -> None:
    """Create durable review queue. Failure is fatal; never advance on write failure."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DEFERRED_DB_V63, timeout=15) as con:
        con.execute("PRAGMA busy_timeout=15000")
        con.execute("""
            CREATE TABLE IF NOT EXISTS deferred_jobs (
                scan_index INTEGER PRIMARY KEY,
                scan_link TEXT NOT NULL,
                category TEXT NOT NULL,
                reason TEXT NOT NULL,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                occurrences INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'pending',
                CHECK(status IN ('pending', 'resolved'))
            )
        """)


def export_deferred_csv_v63() -> None:
    """Human-readable report; SQLite remains the authoritative queue."""
    report = DATA_DIR / "deferred_jobs.csv"
    temp = report.with_suffix('.csv.tmp')
    with sqlite3.connect(DEFERRED_DB_V63, timeout=15) as con:
        rows = con.execute("""
            SELECT scan_index, scan_link, category, reason, first_seen,
                   last_seen, occurrences, status
            FROM deferred_jobs ORDER BY scan_index
        """).fetchall()
    with temp.open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(('scan_index', 'scan_link', 'category', 'reason',
                         'first_seen', 'last_seen', 'occurrences', 'status'))
        writer.writerows(rows)
    os.replace(temp, report)


def deferred_pending_v63(index: int) -> bool:
    with sqlite3.connect(DEFERRED_DB_V63, timeout=15) as con:
        row = con.execute(
            "SELECT status FROM deferred_jobs WHERE scan_index=?", (int(index),)
        ).fetchone()
    return bool(row and row[0] == 'pending')


def defer_index_v63(index: int, chat_id: str, status: str, reason: str) -> None:
    """Commit review item BEFORE the caller advances scan_state.json.

    A crash between these operations is recoverable: startup recognizes pending
    index and advances without executing it a second time.
    """
    category = ('SOURCE_NOT_FOUND' if any(token in reason for token in ('source', 'vision', 'neighbor', 'match', 'probe'))
                else 'JOB_TIMEOUT' if 'timeout' in reason or 'budget' in reason
                else 'COPY_FAILED' if 'copy' in reason or 'clipboard' in reason
                else 'VISION_FAILED' if 'ocr' in reason or 'image' in reason
                else 'UNCLASSIFIED')
    now = now_iso()
    link = 'https://t.me/c/' + str(chat_id) + '/' + str(index)
    with sqlite3.connect(DEFERRED_DB_V63, timeout=15) as con:
        con.execute('PRAGMA busy_timeout=15000')
        con.execute('''
          INSERT INTO deferred_jobs
          (scan_index,scan_link,category,reason,first_seen,last_seen,occurrences,status)
          VALUES (?,?,?,?,?,?,1,'pending')
          ON CONFLICT(scan_index) DO UPDATE SET
            category=excluded.category, reason=excluded.reason,
            last_seen=excluded.last_seen,
            occurrences=deferred_jobs.occurrences+1,
            status='pending'
        ''', (int(index), link, category, str(status) + ': ' + str(reason), now, now))
    try:
        export_deferred_csv_v63()
    except Exception as exc:
        # A failed convenience export must never undo a committed queue item.
        log(f'V63 REPORT EXPORT FAILED index={index} reason={exc!r}')
    log(f'V63 DEFERRED index={index} category={category} reason={reason!r} queue={DEFERRED_DB_V63}')


def main() -> int:
    ensure_dirs()
    init_split_logs_v29()
    start_physical_escape_watcher()
    init_scan_db()
    init_deferred_db_v63()

    settings = load_config()
    from helper_forward import forward_original_post
    helper_recipient = helper_load_recipient()
    log("HELPER RECIPIENT configured")
    state = load_state(
        settings
    )

    current = int(
        state["resume_index"]
    )
    full_pipeline_mode = _full_pipeline_enabled()
    full_pipeline_target = _full_pipeline_target_count()
    full_pipeline_scope_path = _full_pipeline_scope_path()
    full_pipeline_scope_created_at = datetime.now().astimezone().isoformat(
        timespec="seconds"
    )
    full_pipeline_records: list[dict[str, Any]] = []
    full_pipeline_reached = False

    if full_pipeline_mode:
        _write_full_pipeline_scope(
            full_pipeline_scope_path,
            target_count=full_pipeline_target,
            created_at_msk=full_pipeline_scope_created_at,
            records=full_pipeline_records,
            stop_reason="running",
            scan_complete=False,
            resume_index=current,
        )
        log(
            "FULL PIPELINE MODE START "
            + "target_count="
            + str(full_pipeline_target)
            + " scope="
            + str(full_pipeline_scope_path)
        )

    log(
        "=== START resume_index="
        + str(current)
        + " ==="
    )

    edge_window = None

    if settings["open_in_edge"]:
        edge_path = find_edge_path(
            settings["edge_path"]
        )
        edge_window = (
            ensure_edge_window(
                edge_path
            )
        )

    ayugram = ensure_ayugram(
        settings
    )

    gap_start = None
    gap_count = 0
    checked = 0
    v63_consecutive_deferred = 0
    v63_deferred_this_run = 0

    while (
        settings["max_indices"] is None
        or checked < settings["max_indices"]
    ):
        # A previous run may have committed the queue row then crashed before
        # updating scan_state.json. Skip that pending row without replaying UI.
        if deferred_pending_v63(current):
            state['last_checked_index'] = current
            state['first_missing_index'] = None
            state['resume_index'] = current + 1
            save_state(state)
            gap_start = None
            gap_count = 0
            log(f'V63 ALREADY DEFERRED index={current} next={current + 1}')
            checked += 1
            current += 1
            continue

        status, record = scan_one(
            settings,
            edge_window,
            ayugram,
            current,
        )

        checked += 1

        if status in {"uncertain", "recoverable_uncertain"}:
            reason_v63 = (_LAST_SCAN_UNCERTAIN_REASON_V63 or status).lower()
            # Infrastructure faults are not per-post errors: fail safely.
            v63_infrastructure_failure = (
                'screen_grab_failed' in reason_v63
                or 'missing_toast_stale' in reason_v63
                or 'dependency_missing' in reason_v63
            )
            # After a sequence of distinct failures, treat it as an outage,
            # not hundreds of unrelated bad posts. Preserve the current index.
            if not v63_infrastructure_failure and v63_consecutive_deferred < V63_MAX_CONSECUTIVE_DEFERRALS:
                defer_index_v63(current, settings['chat_id'], status, reason_v63)
                # The queue row is committed. Advance only after durable write.
                state['last_checked_index'] = current
                state['first_missing_index'] = None
                state['resume_index'] = current + 1
                save_state(state)
                gap_start = None
                gap_count = 0
                v63_consecutive_deferred += 1
                v63_deferred_this_run += 1
                log(f'V63 CONTINUE after deferred index={current} next={current + 1} consecutive={v63_consecutive_deferred}')
                current += 1
                continue
            log(f'V63 SAFETY STOP index={current} reason={reason_v63!r} consecutive={v63_consecutive_deferred}')
            # Never skip an index that was not confidently classified.
            state[
                "resume_index"
            ] = current
            state[
                "first_missing_index"
            ] = gap_start
            state[
                "last_checked_index"
            ] = current
            save_state(state)

            rebuild_messages_csv(
                settings[
                    "messages_csv"
                ]
            )

            log(
                "STOP uncertain index="
                + str(current)
                + "; resume preserved."
            )

            log(
                "RESUME_PRESERVED index="
                + str(current)
                + " resume_index="
                + str(state["resume_index"])
                + " last_checked_index="
                + str(state["last_checked_index"])
            )

            if status == "recoverable_uncertain":
                if full_pipeline_mode:
                    _write_full_pipeline_scope(
                        full_pipeline_scope_path,
                        target_count=full_pipeline_target,
                        created_at_msk=full_pipeline_scope_created_at,
                        records=full_pipeline_records,
                        stop_reason="recoverable_uncertain",
                        scan_complete=False,
                        resume_index=current,
                    )
                log(
                    "RECOVERABLE_UNCERTAIN index="
                    + str(current)
                    + " exit_code="
                    + str(RECOVERABLE_UNCERTAIN_EXIT_CODE)
                )
                return RECOVERABLE_UNCERTAIN_EXIT_CODE

            raise RuntimeError(
                "Не удалось надёжно разобрать индекс "
                + str(current)
                + ". Индекс сохранён для повторной попытки. "
                "Смотри Logs\\01_link_scanner.log и debug PNG. "
                "При необходимости запусти Probe_AyuGram_UIA.ahk."
            )

        v63_consecutive_deferred = 0

        if status == "skip_duplicate_source":
            # V36: source_post_link was already present in scan.db. This is a
            # confident normal classification, so advance the closed-chat index.
            gap_start = None
            gap_count = 0
            state["last_checked_index"] = current
            state["first_missing_index"] = None
            state["resume_index"] = current + 1
            save_state(state)
            log(
                "SKIPPED_DUPLICATE_SOURCE V36 index="
                + str(current)
                + " next="
                + str(current + 1)
            )
            current += 1
            continue

        if status == "skip_unsupported_message":
            # UNSUPPORTED MESSAGE SKIP V35: normal skip, no DB/CSV/job row.
            # Keep the V31 missing-gap semantics unchanged.
            gap_start = None
            gap_count = 0
            state["last_checked_index"] = current
            state["first_missing_index"] = None
            state["resume_index"] = current + 1
            save_state(state)
            log(
                "SKIPPED_UNSUPPORTED_MESSAGE V35 index="
                + str(current)
                + " next="
                + str(current + 1)
            )
            current += 1
            continue

        if status == "skip_short_nonforward":
            # SHORT NONFORWARD V34: normal skip.
            gap_start = None
            gap_count = 0

            state[
                "last_checked_index"
            ] = current
            state[
                "first_missing_index"
            ] = None
            state[
                "resume_index"
            ] = current + 1
            save_state(state)

            log(
                "SKIPPED_SHORT_NONFORWARD V34 index="
                + str(current)
                + " next="
                + str(current + 1)
            )

            current += 1
            continue

        if status == "skip_no_forward":
            # Existing Telegram message without Forwarded from:
            # normal skip, no DB/CSV row, continue to the next index.
            gap_start = None
            gap_count = 0

            state[
                "last_checked_index"
            ] = current
            state[
                "first_missing_index"
            ] = None
            state[
                "resume_index"
            ] = current + 1
            save_state(state)

            log(
                "SKIPPED_NO_FORWARD V21 index="
                + str(current)
                + " next="
                + str(current + 1)
            )

            current += 1
            continue

        if status == "skip_hidden_source":
            # Source was deliberately hidden by the Telegram user.
            # Normal skip: no DB/CSV row and it does not count as missing.
            gap_start = None
            gap_count = 0

            state[
                "last_checked_index"
            ] = current
            state[
                "first_missing_index"
            ] = None
            state[
                "resume_index"
            ] = current + 1
            save_state(state)

            log(
                "SKIPPED_HIDDEN_SOURCE V22 index="
                + str(current)
                + " next="
                + str(current + 1)
            )

            current += 1
            continue

        if status == "skip_no_chat":
            # AyuGram is on "Select a chat to start messaging".
            # Treat as a normal index skip, not missing and not uncertain.
            gap_start = None
            gap_count = 0

            state[
                "last_checked_index"
            ] = current
            state[
                "first_missing_index"
            ] = None
            state[
                "resume_index"
            ] = current + 1
            save_state(state)

            log(
                "SKIPPED_NO_CHAT V23 index="
                + str(current)
                + " next="
                + str(current + 1)
            )

            current += 1
            continue

        if status == "skip_special_giveaway":
            # V27 Telegram built-in Giveaway Prizes service card.
            gap_start = None
            gap_count = 0

            state["last_checked_index"] = current
            state["first_missing_index"] = None
            state["resume_index"] = current + 1
            save_state(state)

            log(
                "SKIPPED_SPECIAL_GIVEAWAY V27 index="
                + str(current)
                + " next="
                + str(current + 1)
            )

            current += 1
            continue

        if status == "skip_source_inaccessible":
            # V28 Telegram explicitly says the forwarded channel is inaccessible.
            gap_start = None
            gap_count = 0

            state["last_checked_index"] = current
            state["first_missing_index"] = None
            state["resume_index"] = current + 1
            save_state(state)

            log(
                "SKIPPED_SOURCE_INACCESSIBLE V28 index="
                + str(current)
                + " next="
                + str(current + 1)
            )

            current += 1
            continue

        if status == "missing":
            if gap_start is None:
                gap_start = current
                gap_count = 1
            else:
                gap_count += 1

            state[
                "last_checked_index"
            ] = current
            state[
                "first_missing_index"
            ] = gap_start
            state[
                "resume_index"
            ] = gap_start
            save_state(state)

            if (
                gap_count
                >= settings[
                    "missing_stop"
                ]
            ):
                log(
                    "STOP "
                    + str(gap_count)
                    + " consecutive missing; "
                    + "resume_index="
                    + str(gap_start)
                )

                rebuild_messages_csv(
                    settings[
                        "messages_csv"
                    ]
                )

                if full_pipeline_mode:
                    _write_full_pipeline_scope(
                        full_pipeline_scope_path,
                        target_count=full_pipeline_target,
                        created_at_msk=full_pipeline_scope_created_at,
                        records=full_pipeline_records,
                        stop_reason="actual_end_confirmed",
                        scan_complete=True,
                        resume_index=gap_start,
                    )

                return 0

        else:
            gap_start = None
            gap_count = 0

            if record is not None:
                saved = save_scan_record(
                    record
                )

                rebuild_messages_csv(
                    settings[
                        "messages_csv"
                    ]
                )

                if saved:
                    # The same scan index may run again after a crash before resume_index.
                    # Persist the safety marker *before* any possible Forward action.
                    existing_forward_status = helper_get_forward_status(current)
                    if existing_forward_status is not None:
                        log(f"HELPER FORWARD SKIP index={current} "
                            f"persisted_status={existing_forward_status!r}")
                    else:
                        # "unknown" is intentionally conservative: on a crash we cannot
                        # know whether the send was performed, so never retry blindly.
                        helper_set_forward_status(current, "unknown")
                        try:
                            point = record.get("_helper_forward_point")
                            forward_result = forward_original_post(
                                ayugram, point, helper_recipient, log=log,
                                click=mouse_click, check_cancel=check_index_timeout,
                            ) if point is not None else "failed"
                        except Exception as forward_exc:
                            log(f"HELPER FORWARD WARN index={current} error={forward_exc!r}")
                            forward_result = "unknown"
                        helper_set_forward_status(current, forward_result)
                        log(f"HELPER FORWARD END index={current} status={forward_result}")

                if not saved:
                    log(
                        "SKIPPED_DUPLICATE V21 index="
                        + str(current)
                        + " next="
                        + str(current + 1)
                    )
                elif full_pipeline_mode:
                    full_pipeline_records.append(
                        _full_pipeline_scope_record(record)
                    )
                    _write_full_pipeline_scope(
                        full_pipeline_scope_path,
                        target_count=full_pipeline_target,
                        created_at_msk=full_pipeline_scope_created_at,
                        records=full_pipeline_records,
                        stop_reason="running",
                        scan_complete=False,
                        resume_index=current + 1,
                    )
                    log(
                        "FULL PIPELINE NEW RECORD "
                        + "saved_count="
                        + str(len(full_pipeline_records))
                        + " target="
                        + str(full_pipeline_target)
                        + " index="
                        + str(record["index"])
                    )
                    if len(full_pipeline_records) >= full_pipeline_target:
                        full_pipeline_reached = True

            state[
                "last_checked_index"
            ] = current
            state[
                "first_missing_index"
            ] = None
            state[
                "resume_index"
            ] = current + 1
            save_state(state)

            if full_pipeline_reached:
                if full_pipeline_mode:
                    _write_full_pipeline_scope(
                        full_pipeline_scope_path,
                        target_count=full_pipeline_target,
                        created_at_msk=full_pipeline_scope_created_at,
                        records=full_pipeline_records,
                        stop_reason="batch_target_reached",
                        scan_complete=False,
                        resume_index=current + 1,
                    )
                log(
                    "STOP FULL PIPELINE TARGET REACHED "
                    + "saved_count="
                    + str(len(full_pipeline_records))
                )
                log(f'V63 SUMMARY deferred_this_run={v63_deferred_this_run} queue={DEFERRED_DB_V63}')
                return 0

        current += 1

    state[
        "resume_index"
    ] = (
        gap_start
        if gap_start is not None
        else current
    )
    state[
        "first_missing_index"
    ] = gap_start
    save_state(state)

    rebuild_messages_csv(
        settings["messages_csv"]
    )

    if settings["max_indices"] is None:
        log(
            "SCAN LOOP ENDED; resume_index="
            + str(state["resume_index"])
        )
    else:
        log(
            "MAX limit reached; resume_index="
            + str(state["resume_index"])
        )

        if full_pipeline_mode:
            _write_full_pipeline_scope(
                full_pipeline_scope_path,
                target_count=full_pipeline_target,
                created_at_msk=full_pipeline_scope_created_at,
                records=full_pipeline_records,
                stop_reason="max_indices_reached",
                scan_complete=False,
                resume_index=int(state["resume_index"]),
            )

    log(f'V63 SUMMARY deferred_this_run={v63_deferred_this_run} queue={DEFERRED_DB_V63}')
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(
            main()
        )
    except Exception as exception:
        log(
            "FATAL "
            + repr(exception)
            + "\n"
            + traceback.format_exc()
        )

        print(
            "Ошибка:",
            exception,
        )

        raise
