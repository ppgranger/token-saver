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

"""Static, line-addressable outlines and sanitized symbol extraction."""

from __future__ import annotations

import ast
import copy
import pathlib
import re
import warnings
from typing import TYPE_CHECKING

from src import delta_redaction
from src import outline_blocks
from src import outline_lexer

if TYPE_CHECKING:
    from collections.abc import Iterator

MAX_SOURCE_BYTES = 1_048_576
_Definition = ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
_Entry = _Definition | ast.Import | ast.ImportFrom


def _entries(
    node: ast.AST, masked: list[str] | None, scope: str = ""
) -> Iterator[tuple[str, _Entry]]:
    """Walk statement suites in source order, carrying lexical names."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, _Definition):
            name = f"{scope}.{child.name}" if scope else child.name
            # A hidden parent must not reappear in a child's dotted name.
            if masked is not None and masked[child.lineno - 1].strip() == "***":
                name = "***"
            yield name, child
            yield from _entries(child, masked, name)
        elif isinstance(child, (ast.Import, ast.ImportFrom)):
            yield "", child
        elif isinstance(child, (ast.stmt, ast.ExceptHandler, ast.match_case)):
            yield from _entries(child, masked, scope)


def _start(node: _Entry, lines: list[str]) -> int:
    """Include the first decorator, even with parentheses spanning lines."""
    if not isinstance(node, _Definition) or not node.decorator_list:
        return node.lineno
    first = node.decorator_list[0].lineno
    while first > 1 and not lines[first - 1].lstrip().startswith("@"):
        first -= 1
    return first


def _summary(
    name: str, node: _Entry, lines: list[str], masked: list[str]
) -> str:
    """Render a signature without evaluating defaults, annotations or bases."""
    first = node.lineno - 1
    if name == "***":
        return "***"
    if isinstance(node, _Definition):
        # A normalized AST can restore an expression removed by line-based
        # redaction. Avoid unparsing a changed header, including multiline
        # defaults; the masked excerpt remains available through symbol lookup.
        body = node.body[0]
        last = body.lineno - 1
        # A suite can begin on the same line as the closing colon.
        if lines[last].encode("utf-8")[: body.col_offset].strip():
            last += 1
        if lines[first:last] != masked[first:last]:
            if isinstance(node, ast.ClassDef):
                return f"class {name}(***)"
            prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
            return f"{prefix}def {name}(***)"
        header = copy.copy(node)
        header.name = name
        header.body = []
        header.decorator_list = []
        return ast.unparse(header).removesuffix(":")
    if lines[first : node.end_lineno] != masked[first : node.end_lineno]:
        return "***"
    return ast.unparse(node)


_LANGUAGES = {
    "ts": "typescript",
    "tsx": "typescript",
    "mts": "typescript",
    "cts": "typescript",
    "js": "javascript",
    "jsx": "javascript",
    "mjs": "javascript",
    "cjs": "javascript",
    "java": "java",
    "go": "go",
    "rs": "rust",
}


def language_for(path: str) -> str:
    """Choose the source language by suffix, retaining Python as default.

    Args:
        path: A filename or path. The file is never opened.

    Returns:
        A language identifier accepted by describe and symbol_ranges.
    """
    suffix = pathlib.PurePath(path).suffix.lower().lstrip(".")
    return _LANGUAGES.get(suffix, "python")


def _language(language: str) -> str:
    """Accept canonical language names and their file extension aliases."""
    language = _LANGUAGES.get(language, language)
    if language != "python" and language not in _LANGUAGES.values():
        raise ValueError("unsupported source language")
    return language


def sanitize_source(source: str, *, language: str = "python") -> str:
    """Mask a complete source file before capture or partial display.

    Args:
        source: Source text, including incomplete code for line selection.
        language: Language identifier returned by language_for.

    Returns:
        Best-effort masking of recognized credentials with intact line endings.

    Raises:
        ValueError: Unsupported language, invalid text or oversized source.
    """
    if not isinstance(source, str):
        raise ValueError("expected source text")
    try:
        if len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
            raise ValueError("source exceeds size limit")
    except UnicodeError:
        raise ValueError(
            f"invalid {language.capitalize()} source encoding"
        ) from None
    language = _language(language)
    if language != "python":
        source = outline_lexer.mask_bindings(source, language)
    return delta_redaction.sanitize(source)


def _python_entries(
    source: str, safe: str, *, selecting: bool
) -> Iterator[outline_blocks.Entry]:
    """Pair original AST positions with sanitized source offsets."""
    with warnings.catch_warnings():
        # Parser warnings can include excerpts from the unmasked source.
        warnings.simplefilter("ignore")
        tree = ast.parse(source)
    lines = source.split("\n")
    masked = safe.split("\n")
    starts = [0]
    starts.extend(m.end() for m in re.finditer("\n", safe))
    for name, node in _entries(tree, None if selecting else masked):
        first = _start(node, lines)
        last = node.end_lineno or node.lineno
        summary = "" if selecting else _summary(name, node, lines, masked)
        yield outline_blocks.Entry(
            name,
            first,
            last,
            summary,
            starts[first - 1],
            starts[last - 1] + len(masked[last - 1]),
        )


def _index(
    source: str, language: str, *, selecting: bool = False
) -> tuple[str, Iterator[outline_blocks.Entry]]:
    """Use normalized physical line numbers for all language front ends."""
    language = _language(language)
    safe = sanitize_source(source, language=language)
    if "\x00" in source:
        raise ValueError(f"invalid {language.capitalize()} source")
    safe = safe.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if language == "python":
        source = source.removeprefix("\ufeff").replace("\r\n", "\n")
        source = source.replace("\r", "\n")
        return safe, _python_entries(source, safe, selecting=selecting)
    return safe, outline_blocks.entries(safe, language)


def symbol_ranges(
    source: str, *, language: str = "python"
) -> dict[str, list[tuple[int, int]]]:
    """Index qualified names for later lookup in masked source snapshots.

    Args:
        source: Full original UTF-8 text.
        language: A language returned by language_for.

    Returns:
        Each visible dotted name's one-based inclusive ranges in source order.
        Repeated declarations keep all positions to detect ambiguous names.

    Raises:
        ValueError: Invalid, oversized or excessively complex source or index.
    """
    result: dict[str, list[tuple[int, int]]] = {}
    total = 0
    try:
        _, entries = _index(source, language)
        for entry in entries:
            name = entry.name
            if (
                not name
                or "*" in name
                or delta_redaction.sanitize(name) != name
            ):
                continue
            total += len(name.encode("utf-8"))
            if total > MAX_SOURCE_BYTES:
                raise ValueError("symbol index exceeds size limit")
            result.setdefault(name, []).append((entry.first, entry.last))
    except (SyntaxError, RecursionError, OverflowError, MemoryError):
        raise ValueError("invalid or overly complex source") from None
    return result


def describe(
    source: str, *, symbol: str | None = None, language: str = "python"
) -> str:
    """Describe definitions and imports without executing or importing code.

    Args:
        source: UTF-8 text of at most one MiB.
        symbol: Dotted definition name, or a short name unique in the file.
        language: Python uses the interpreter's AST. JavaScript, TypeScript,
            Go, Java and Rust use lexical declaration and block recognition.

    Returns:
        Imports and qualified signatures with inclusive line ranges, or the
        selected definition including decorators and original indentation.
        Output uses LF line endings and best-effort credential masking.

    Raises:
        ValueError: Invalid, oversized or excessively complex source, an
            oversized outline, or an invalid, missing or ambiguous symbol.
    """
    if symbol is not None:
        if not isinstance(symbol, str):
            raise ValueError("expected a dotted symbol")
        checked = symbol
        if _language(language) in {"javascript", "typescript"}:
            checked = symbol.replace("$", "_")
        if not all(part.isidentifier() for part in checked.split(".")):
            raise ValueError("expected a dotted symbol")
    try:
        safe, entries = _index(source, language, selecting=symbol is not None)
        rows = []
        selected = None
        size = 0
        for entry in entries:
            if symbol is not None:
                if (
                    entry.name == symbol
                    or entry.name.rsplit(".", 1)[-1] == symbol
                ):
                    if selected is not None:
                        raise ValueError(
                            "ambiguous symbol. Use a unique qualified name"
                        )
                    selected = entry
                continue
            location = f"L{entry.first}"
            if entry.last != entry.first:
                location += f"-{entry.last}"
            row = f"{location} {delta_redaction.sanitize(entry.summary)}"
            size += len(row.encode("utf-8")) + 1
            if size > MAX_SOURCE_BYTES:
                raise ValueError("outline exceeds size limit")
            rows.append(row)
        if symbol is None:
            return "\n".join(rows)
        if selected is None:
            raise ValueError("symbol not found")
        return safe[selected.start : selected.end]
    except SyntaxError as error:
        line = error.lineno
        location = f" at line {line}" if line is not None else ""
        raise ValueError(f"invalid Python source{location}") from None
    except (RecursionError, OverflowError, MemoryError):
        raise ValueError("source is too complex") from None
