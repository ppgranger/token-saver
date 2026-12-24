# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Opt-in local recall of sanitized output without command or file access.

Only capture and retrieval touch disk. Selectors operate on the saved text,
even if the original files have changed or disappeared.
"""

from __future__ import annotations

import os
import re
import sqlite3

import src
from src import config
from src import delta_redaction
from src import delta_store


def open_store() -> delta_store.Store:
    """Open Recall history with its own lifetime, quota and data directory.

    Returns:
        A context manager for the private snapshot store.

    Raises:
        OSError: The directory or database is inaccessible.
        ValueError: The path, settings or database schema is unsafe.
        sqlite3.Error: The database could not be opened.
    """
    base = os.environ.get("TOKEN_SAVER_DB_DIR") or src.data_dir()
    return delta_store.Store(
        os.path.join(base, "recall"),
        retention_hours=config.get("recall_retention_hours"),
        max_runs=config.get("recall_max_runs"),
    )


def remember(
    capture: str,
    summary: str,
    *,
    redacted: bool = False,
) -> str | None:
    """Save a sanitized capture and its preview after explicit opt-in.

    Args:
        capture: Complete output before lossy compression.
        summary: Preview as displayed, before appending a retrieval hint.
        redacted: A processor applied its own masking. Decline the capture
            because its proprietary rules cannot be applied to omitted lines.

    Returns:
        An opaque ID, or None when capture is unsafe or storage unavailable.
        Callers report failure without exposing command or output content.
    """
    if redacted or not capture.strip() or not config.get("enabled"):
        return None
    if len(capture) > delta_store.MAX_PAYLOAD_BYTES:
        return None
    safe = delta_redaction.sanitize(capture)
    preview = delta_redaction.sanitize(summary)
    payload = {"schema": 1, "capture": safe}
    if preview != safe:
        payload["summary"] = preview
    try:
        with open_store() as store:
            return store.save("recall", payload)
    except (OSError, ValueError, sqlite3.Error):
        return None


def parse_range(value: str) -> tuple[int, int]:
    """Parse a one-based inclusive range for saved output or source lines.

    Args:
        value: A pair of positive line numbers separated by a colon.

    Returns:
        The first and last requested line numbers.

    Raises:
        ValueError: The range is malformed, nonpositive or reversed.
    """
    if not re.fullmatch(r"[0-9]{1,10}:[0-9]{1,10}", value):
        raise ValueError("Expected FIRST:LAST")
    start, end = map(int, value.split(":"))
    if not 1 <= start <= end:
        raise ValueError("Expected 1 <= FIRST <= LAST")
    return start, end


def select_lines(
    text: str,
    lines: tuple[int, int] | None,
    *,
    filename: str | None = None,
) -> str:
    """Select a slice or exact search hits without opening a supplied path.

    Args:
        text: Already masked output or source text.
        lines: Inclusive one-based interval, or None for every line.
        filename: Exact path prefix of grep/rg matches. With this selector,
            the range addresses source line numbers instead of output rows.

    Returns:
        Matching lines in original order with their existing line endings.
    """
    if filename is None:
        if lines is None:
            return text
        return "".join(text.splitlines(keepends=True)[lines[0] - 1 : lines[1]])
    prefix = filename + ":"
    matches = []
    for row in text.splitlines(keepends=True):
        if not row.startswith(prefix):
            continue
        if lines is not None:
            number = re.match(r"([0-9]{1,10}):", row[len(prefix) :])
            if not number or not lines[0] <= int(number[1]) <= lines[1]:
                continue
        matches.append(row)
    return "".join(matches)


def read(
    context_id: str,
    *,
    full: bool = False,
    filename: str | None = None,
    lines: tuple[int, int] | None = None,
) -> str | None:
    """Return a preview, complete capture or selection from one snapshot.

    Args:
        context_id: Full ID or unambiguous prefix of at least five characters.
        full: Return all retained lines instead of the compressed preview.
        filename: Exact search path to filter, without filesystem access.
        lines: Inclusive output rows or source lines with a filename.

    Returns:
        Masked text, or None when the record or requested selection is absent.

    Raises:
        ValueError: Invalid ID, ambiguous prefix or malformed snapshot.
        OSError: The private database cannot be accessed.
        sqlite3.Error: The database cannot be read safely.
    """
    with open_store() as store:
        payload = store.get_by_prefix(context_id)
    if payload is None:
        return None
    capture = payload.get("capture")
    preview = payload.get("summary", capture)
    if (
        payload.get("schema") != 1
        or isinstance(payload.get("schema"), bool)
        or not isinstance(capture, str)
        or not isinstance(preview, str)
    ):
        raise ValueError("Invalid recall snapshot")
    if not full and filename is None and lines is None:
        return delta_redaction.sanitize(preview)
    safe = delta_redaction.sanitize(capture)
    return select_lines(safe, lines, filename=filename) or None
