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

"""Static, line-addressable Python outlines and sanitized symbol extraction."""

from __future__ import annotations

import ast
import copy
import warnings
from typing import TYPE_CHECKING

from src import delta_redaction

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


def _render(tree: ast.Module, source: str, symbol: str | None) -> str:
    """Mask before slicing so secrets spanning a block boundary stay masked."""
    lines = source.split("\n")
    masked = delta_redaction.sanitize(source).split("\n")
    rows = []
    selected = None
    size = 0
    for name, node in _entries(tree, masked if symbol is None else None):
        start = _start(node, lines)
        end = node.end_lineno or node.lineno
        if symbol is not None:
            if name == symbol or name.rsplit(".", 1)[-1] == symbol:
                if selected is not None:
                    raise ValueError(
                        "ambiguous symbol. Use a unique qualified name"
                    )
                selected = (start, end)
            continue

        location = f"L{start}-{end}" if start != end else f"L{start}"
        summary = delta_redaction.sanitize(_summary(name, node, lines, masked))
        row = f"{location} {summary}"
        size += len(row.encode("utf-8")) + 1
        if size > MAX_SOURCE_BYTES:
            raise ValueError("outline exceeds size limit")
        rows.append(row)

    if symbol is None:
        return "\n".join(rows)
    if selected is None:
        raise ValueError("symbol not found")
    start, end = selected
    return "\n".join(masked[start - 1 : end])


def describe(source: str, *, symbol: str | None = None) -> str:
    """Describe a Python module without executing or importing it.

    Args:
        source: UTF-8 Python text of at most one MiB.
        symbol: Dotted definition name, or a short name unique in the module.

    Returns:
        Imports and qualified signatures with inclusive line ranges, or the
        selected definition including decorators and original indentation.
        Output uses LF line endings and best-effort credential masking.

    Raises:
        ValueError: Invalid, oversized or excessively complex source, an
            oversized outline, or an invalid, missing or ambiguous symbol.
    """
    if symbol is not None and (
        not isinstance(symbol, str)
        or not all(part.isidentifier() for part in symbol.split("."))
    ):
        raise ValueError("expected a dotted Python symbol")
    if not isinstance(source, str):
        raise ValueError("expected Python source text")
    try:
        if len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
            raise ValueError("Python source exceeds size limit")
        # Python 3.10 reports NULs as ValueError instead of SyntaxError.
        if "\x00" in source:
            raise ValueError("invalid Python source")
        source = source.removeprefix("\ufeff").replace("\r\n", "\n")
        source = source.replace("\r", "\n")
        # Parser warnings can include excerpts from the unmasked source.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(source)
        return _render(tree, source, symbol)
    except (SyntaxError, UnicodeError) as error:
        line = error.lineno if isinstance(error, SyntaxError) else None
        location = f" at line {line}" if line else ""
        raise ValueError(f"invalid Python source{location}") from None
    except (RecursionError, OverflowError, MemoryError):
        raise ValueError("Python source is too complex") from None
