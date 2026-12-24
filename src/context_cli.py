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

"""Explore local source and retrieve sanitized context snapshots."""

from __future__ import annotations

import os
import pathlib
import sqlite3
import sys
from typing import TYPE_CHECKING

from src import changes
from src import config
from src import delta_redaction
from src import outline
from src import recall

if TYPE_CHECKING:
    import argparse


def session_name(value: str) -> str:
    """Reject blank session scopes to avoid accidental unscoped access."""
    if not value.strip() or len(value) > 256:
        raise ValueError("Invalid session")
    return value


def write_capture(text: str) -> None:
    """Write UTF-8 output without translating existing CRLFs a second time.

    Args:
        text: Captured lines or generated text with its own line endings.
    """
    stream = getattr(sys.stdout, "buffer", None)
    if stream is None:
        sys.stdout.write(text)
    else:
        stream.write(text.encode("utf-8"))


def _show(args: argparse.Namespace) -> None:
    """Print a snapshot selection, distinguishing absent from invalid data."""
    if args.full and (args.file is not None or args.lines is not None):
        print("--full cannot be combined with filters.", file=sys.stderr)
        raise SystemExit(2)
    try:
        result = recall.read(
            args.context_id,
            full=args.full,
            filename=args.file,
            lines=args.lines,
            trace=args.trace,
            symbol=args.symbol,
        )
    except (OSError, ValueError, sqlite3.Error):
        print("Cannot read context safely. Use the full ID.", file=sys.stderr)
        raise SystemExit(2) from None
    if result is None:
        print("Context expired or selection not found.", file=sys.stderr)
        raise SystemExit(1)
    write_capture(result)


def _clear(args: argparse.Namespace) -> None:
    """Delete Recall records independently of Delta and savings statistics."""
    del args
    try:
        with recall.open_store() as store:
            count = store.clear()
    except (OSError, ValueError, sqlite3.Error):
        print("Cannot clear contexts safely.", file=sys.stderr)
        raise SystemExit(2) from None
    print(f"Cleared {count} context(s).")


def report_capture(context_id: str | None) -> None:
    """Report the result of an explicit capture without polluting stdout.

    Args:
        context_id: Opaque snapshot ID, or None if retention was declined.
    """
    if context_id:
        print(f"Context ID: {context_id}", file=sys.stderr)
    else:
        print("Context unavailable. Output retained.", file=sys.stderr)


def _outline(args: argparse.Namespace) -> None:
    """Read bounded UTF-8 source as data, without importing it."""
    path = pathlib.Path(args.path)
    limit = min(config.get("max_output_bytes"), outline.MAX_SOURCE_BYTES)
    try:
        if limit <= 0 or not path.is_file():
            raise ValueError("Expected a regular file")
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            print("Source exceeds the outline size limit.", file=sys.stderr)
            raise SystemExit(2)
        source = data.decode("utf-8-sig")
        language = outline.language_for(args.path)
        safe = outline.sanitize_source(source, language=language)
        if args.lines is not None:
            result = recall.select_lines(safe, args.lines)
            if not result:
                print("Line range outside source.", file=sys.stderr)
                raise SystemExit(1)
        else:
            result = outline.describe(
                source, symbol=args.symbol, language=language
            )
    except (OSError, ValueError, RecursionError):
        print(
            "Cannot read source or resolve a unique symbol.",
            file=sys.stderr,
        )
        raise SystemExit(2) from None
    if args.remember or args.session:
        ranges = {}
        try:
            ranges = outline.symbol_ranges(source, language=language)
        except ValueError:
            # Line selection works even for incomplete source.
            print("Source index unavailable.", file=sys.stderr)
        relative = ""
        try:
            relative = path.resolve().relative_to(pathlib.Path.cwd()).as_posix()
        except (ValueError, OSError, RuntimeError):
            # External paths stay private. Only local paths can match a patch.
            print("Source path excluded from change matching.", file=sys.stderr)
        metadata = {
            "language": language,
            "symbols": ranges,
            "path": delta_redaction.sanitize(relative),
        }
        saved = recall.retain(
            safe,
            result,
            source=metadata,
            session=args.session or os.environ.get("TOKEN_SAVER_SESSION", ""),
        )
        report_capture(saved.context_id)
    write_capture(result)


def _changes(args: argparse.Namespace) -> None:
    """Compare saved patches with error locations without accessing source."""
    try:
        text = changes.explain(
            args.diff_id,
            args.diagnostics_id,
            sources=tuple(args.source),
            previous=args.previous,
        )
    except (OSError, ValueError, sqlite3.Error):
        print(
            "Cannot match snapshots. Check IDs and patch format.",
            file=sys.stderr,
        )
        raise SystemExit(2) from None
    write_capture(text)


def _mcp(args: argparse.Namespace) -> None:
    """Run the scoped, read-only stdio adapter only when explicitly selected."""
    # Do not import protocol handling on ordinary CLI invocations.
    # pylint: disable-next=import-outside-toplevel
    from src import mcp_server  # noqa: PLC0415

    session = args.session or os.environ.get("TOKEN_SAVER_SESSION", "")
    if not session.strip():
        print("Set --session or TOKEN_SAVER_SESSION.", file=sys.stderr)
        raise SystemExit(2)
    mcp_server.serve(session, sys.stdin.buffer, sys.stdout.buffer)


def add_context_parsers(subparsers: argparse._SubParsersAction) -> None:
    """Register local exploration and context management commands.

    Args:
        subparsers: Main CLI command group.
    """
    show = subparsers.add_parser("show", help="Read a saved context")
    show.add_argument("context_id", help="ID or unique prefix (5+ characters)")
    show.add_argument("--full", action="store_true", help="All captured text")
    show.add_argument("--file", help="Exact search or Git file path")
    show.add_argument("--trace", help="Exact trace, span or request ID")
    show.add_argument("--symbol", help="Saved short or qualified symbol")
    show.add_argument(
        "--lines",
        type=recall.parse_range,
        metavar="FIRST:LAST",
        help="Output rows, or source line numbers with --file (inclusive)",
    )
    show.set_defaults(handler=_show)
    history = subparsers.add_parser("recall", help="Manage saved contexts")
    commands = history.add_subparsers(dest="action", required=True)
    clear = commands.add_parser("clear", help="Delete all saved contexts")
    clear.set_defaults(handler=_clear)
    code = subparsers.add_parser(
        "outline", help="Inspect Python, JS, TS, Go, Java or Rust source"
    )
    code.add_argument("path", help="UTF-8 source file in a supported language")
    selectors = code.add_mutually_exclusive_group()
    selectors.add_argument("--symbol", help="Read a class, function or method")
    selectors.add_argument(
        "--lines",
        type=recall.parse_range,
        metavar="FIRST:LAST",
        help="Read an inclusive range of source lines",
    )
    code.add_argument(
        "--remember", action="store_true", help="Keep a masked local snapshot"
    )
    code.add_argument(
        "--session", type=session_name, help="Save in this session"
    )
    code.set_defaults(handler=_outline)
    link = subparsers.add_parser(
        "changes", help="Match captured errors to a diff"
    )
    link.add_argument("diff_id", help="Recall ID of a unified diff")
    link.add_argument("diagnostics_id", help="Recall ID of captured errors")
    link.add_argument(
        "--source", action="append", default=[], help="Outline ID"
    )
    link.add_argument("--previous", help="Previous error capture ID")
    link.set_defaults(handler=_changes)
    server = subparsers.add_parser(
        "mcp", help="Serve saved contexts over stdio"
    )
    server.add_argument(
        "--session", type=session_name, help="Scope of shared IDs"
    )
    server.set_defaults(handler=_mcp)
