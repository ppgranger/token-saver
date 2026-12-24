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

"""Explore local Python source and retrieve sanitized context snapshots."""

from __future__ import annotations

import pathlib
import sqlite3
import sys
from typing import TYPE_CHECKING

from src import config
from src import delta_redaction
from src import outline
from src import recall

if TYPE_CHECKING:
    import argparse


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
    """Read bounded UTF-8 Python source as data, without importing it."""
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
        if args.lines is not None:
            result = recall.select_lines(
                delta_redaction.sanitize(source), args.lines
            )
            if not result:
                print("Line range outside source.", file=sys.stderr)
                raise SystemExit(1)
        else:
            result = outline.describe(source, symbol=args.symbol)
    except (OSError, ValueError, RecursionError):
        print(
            "Cannot read Python source or resolve a unique symbol.",
            file=sys.stderr,
        )
        raise SystemExit(2) from None
    if args.remember:
        report_capture(recall.remember(source, result))
    write_capture(result)


def add_context_parsers(subparsers: argparse._SubParsersAction) -> None:
    """Register local exploration and context management commands.

    Args:
        subparsers: Main CLI command group.
    """
    show = subparsers.add_parser("show", help="Read a saved context")
    show.add_argument("context_id", help="ID or unique prefix (5+ characters)")
    show.add_argument("--full", action="store_true", help="All captured text")
    show.add_argument("--file", help="Exact path in captured search results")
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
        "outline", help="Inspect a Python file without importing it"
    )
    code.add_argument("path", help="UTF-8 Python source file")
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
    code.set_defaults(handler=_outline)
