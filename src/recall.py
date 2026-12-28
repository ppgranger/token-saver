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

import hashlib
import json
import os
import re
import sqlite3
from typing import TYPE_CHECKING, NamedTuple

import src
from src import budget
from src import config
from src import delta_redaction
from src import delta_store
from src import patches
from src.processors import structured_log

if TYPE_CHECKING:
    from collections.abc import Iterator


def _directory() -> str:
    """Resolve the Recall subdirectory of the configured profile."""
    base = os.environ.get("TOKEN_SAVER_DB_DIR") or src.data_dir()
    return os.path.join(base, "recall")


def open_store() -> delta_store.Store:
    """Open Recall history with its own lifetime, quota and data directory.

    Returns:
        A context manager for the private snapshot store.

    Raises:
        OSError: The directory or database is inaccessible.
        ValueError: The path, settings or database schema is unsafe.
        sqlite3.Error: The database could not be opened.
    """
    return delta_store.Store(
        _directory(),
        retention_hours=config.get("recall_retention_hours"),
        max_runs=config.get("recall_max_runs"),
    )


def _session_key(session: str) -> str:
    """Bind MCP and memory to an exact directory and explicit session."""
    if not session.strip():
        return ""
    scope = json.dumps(
        [src.__version__, os.path.realpath(os.getcwd()), session]
    )
    return hashlib.sha256(scope.encode("utf-8")).hexdigest()


class Retention(NamedTuple):
    """Opaque handle and a possible shorter response for an exact repeat."""

    context_id: str | None
    repeated: str | None = None


def retain(
    capture: str,
    summary: str,
    *,
    session: str = "",
    command: str = "",
    status: int | None = None,
    reuse: bool = False,
    source: dict | None = None,
) -> Retention:
    """Retain a masked snapshot, optionally recognizing identical responses.

    Args:
        capture: Input after any format-specific masking.
        summary: Preview as displayed, before appending retrieval hints.
        session: User-selected session, also required for MCP access.
        command: Label used only in the hashed memory comparison scope.
        status: Command exit status if known.
        reuse: Allow a shorter reference when the last response matches.
        source: Optional bounded language, path and symbol coordinates.

    Returns:
        A handle or None on storage failure. Repeated replies only refer to
        live snapshots and never replace critical diagnostic output.
    """
    if not capture.strip() or not config.get("enabled"):
        return Retention(None)
    if len(capture) > delta_store.MAX_PAYLOAD_BYTES:
        return Retention(None)
    safe = delta_redaction.sanitize(capture)
    preview = delta_redaction.sanitize(summary)
    payload: dict = {"schema": 1, "capture": safe}
    if preview != safe:
        payload["summary"] = preview
    if source is not None:
        payload["source"] = source
    try:
        key = _session_key(session)
        scope = "recall"
        if key:
            payload["session"] = key
            payload["status"] = status
            scope = json.dumps([key, command])
        with open_store() as store:
            if key and reuse and not status and command:
                prior = store.latest(scope)
                if prior and prior[1] == payload:
                    hint = f"[Unchanged, token-saver show {prior[0]}]\n"
                    if len(hint) < len(preview) and not any(
                        budget.important(line)
                        for line in patches.physical_lines(safe)
                    ):
                        return Retention(prior[0], hint)
            return Retention(store.save(scope, payload))
    except (OSError, ValueError, sqlite3.Error):
        return Retention(None)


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
        redacted: Decline if a processor applied proprietary masking.

    Returns:
        An opaque ID or None when capture is unsafe or storage unavailable.
    """
    if redacted:
        return None
    return retain(capture, summary).context_id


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
    """Select patch lines, output rows or search hits without opening paths.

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
        return "".join(patches.physical_lines(text)[lines[0] - 1 : lines[1]])
    if text.startswith(("diff --git ", "commit ")):
        items, _ = patches.read_diff(text)
        files = []
        for patch in items:
            if filename and filename in (patch.old, patch.new):
                files.append(
                    patch.text
                    if lines is None
                    else patch.excerpt(filename, lines)
                )
        return "".join(files)
    prefix = filename + ":"
    matches = []
    for row in patches.physical_lines(text):
        if not row.startswith(prefix):
            continue
        if lines is not None:
            number = re.match(r"([0-9]{1,10}):", row[len(prefix) :])
            if not number or not lines[0] <= int(number[1]) <= lines[1]:
                continue
        matches.append(row)
    return "".join(matches)


def load(context_id: str, *, session: str | None = None) -> dict | None:
    """Load a bounded snapshot, enforcing MCP scope for remote readers.

    Args:
        context_id: CLI prefix or full identifier.
        session: When supplied, require an exact ID, session and directory.

    Returns:
        The validated snapshot or None for absent or out-of-scope records.

    Raises:
        ValueError: Invalid ID, ambiguous prefix or malformed snapshot.
        OSError: Unsafe data path.
        sqlite3.Error: Database failure.
    """
    if session is None:
        with open_store() as store:
            payload = store.get_by_prefix(context_id)
    else:
        payload = delta_store.read_only(
            _directory(),
            context_id,
            retention_hours=config.get("recall_retention_hours"),
            max_runs=config.get("recall_max_runs"),
        )
        scope = _session_key(session)
        if not scope or not payload or payload.get("session") != scope:
            return None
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
    payload["capture"] = delta_redaction.sanitize(capture)
    payload["summary"] = delta_redaction.sanitize(preview)
    return payload


def symbols(payload: dict) -> Iterator[tuple[str, int, int]]:
    """Yield validated qualified names and inclusive physical line ranges."""
    source = payload.get("source", {})
    if not isinstance(source, dict) or not isinstance(
        source.get("symbols", {}), dict
    ):
        raise ValueError("Invalid source metadata")
    for name, ranges in source.get("symbols", {}).items():
        if not isinstance(ranges, list):
            raise ValueError("Invalid source ranges")
        for pair in ranges:
            if (
                not isinstance(pair, list)
                or len(pair) != 2
                or not all(isinstance(n, int) for n in pair)
                or not 1 <= pair[0] <= pair[1] <= delta_store.MAX_PAYLOAD_BYTES
            ):
                raise ValueError("Invalid source range")
            yield name, pair[0], pair[1]


def read(
    context_id: str,
    *,
    full: bool = False,
    filename: str | None = None,
    lines: tuple[int, int] | None = None,
    symbol: str | None = None,
    trace: str | None = None,
    session: str | None = None,
) -> str | None:
    """Select a complete masked capture, preview or original evidence.

    Args:
        context_id: Full ID or unique CLI prefix.
        full: Return all retained text.
        filename: Exact search or Git file path.
        lines: Inclusive output rows or source coordinates with a filename.
        symbol: Unique short or qualified name in a captured outline.
        trace: Exact trace, span or request ID.
        session: Restrict to a full ID in this directory and session for MCP.

    Returns:
        Selected text or None if absent or expired.

    Raises:
        ValueError: Conflicting filters, malformed snapshot or ambiguous name.
        OSError: Unsafe database path.
        sqlite3.Error: Database failure.
    """
    if (
        sum(
            (
                full,
                symbol is not None,
                trace is not None,
                filename is not None or lines is not None,
            )
        )
        > 1
    ):
        raise ValueError("Incompatible selectors")
    payload = load(context_id, session=session)
    if payload is None:
        return None
    safe: str = payload["capture"]
    if full:
        return safe
    if symbol is not None:
        matches = []
        for name, first, last in symbols(payload):
            if name == symbol or name.rsplit(".", 1)[-1] == symbol:
                matches.append((first, last))
        if len(matches) > 1:
            raise ValueError("Ambiguous symbol")
        return select_lines(safe, matches[0]) if matches else None
    if trace is not None:
        return structured_log.select_trace(safe, trace) or None
    if filename is not None or lines is not None:
        return select_lines(safe, lines, filename=filename) or None
    preview: str = payload["summary"]
    return preview
