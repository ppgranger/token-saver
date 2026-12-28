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

"""Recognize declarations in balanced, already masked source text."""

from __future__ import annotations

import bisect
import re
from typing import TYPE_CHECKING, NamedTuple

from src import outline_lexer

if TYPE_CHECKING:
    from collections.abc import Iterator

_OPEN = {"(": ")", "[": "]", "{": "}"}
_SCRIPT = {"javascript", "typescript"}
_MODIFIERS = {
    "abstract",
    "async",
    "declare",
    "default",
    "export",
    "final",
    "private",
    "protected",
    "public",
    "static",
    "unsafe",
    "readonly",
    "pub",
    "override",
    "sealed",
    "synchronized",
    "native",
}
_CONTAINERS = {
    "typescript": {"class", "interface", "namespace", "enum", "type"},
    "javascript": {"class"},
    "java": {"class", "interface", "record", "enum"},
    "rust": {"struct", "enum", "mod", "trait", "union", "type"},
    "go": {"type"},
}
_IDENTIFIER = re.compile(r"[^\W\d]\w*|[$\w]*\$[$\w]*")


class Entry(NamedTuple):
    """One declaration in a sanitized source file.

    Attributes:
        name: Qualified name, empty for an import or implementation block.
        first: Inclusive one-based starting line.
        last: Inclusive one-based ending line.
        summary: One-line declaration without its implementation.
        start: Inclusive character offset for exact symbol selection.
        end: Exclusive character offset for exact symbol selection.
    """

    name: str
    first: int
    last: int
    summary: str
    start: int
    end: int


def _pairs(items: list[outline_lexer.Token]) -> dict[int, int]:
    """Pair structured delimiters once so nested signatures can be skipped."""
    stack = []
    pairs = {}
    for index, token in enumerate(items):
        if token.value in _OPEN:
            stack.append(index)
        elif token.value in _OPEN.values():
            if not stack or _OPEN[items[stack[-1]].value] != token.value:
                raise ValueError("unbalanced source delimiters")
            pairs[stack.pop()] = index
    if stack:
        raise ValueError("unbalanced source delimiters")
    return pairs


def _declaration_start(words: list[str]) -> int:
    """Skip Rust attributes, visibility, Java annotations and JS decorators."""
    pos = 0
    while pos < len(words):
        if words[pos] in _MODIFIERS:
            restricted = words[pos : pos + 2] == ["pub", "("]
            pos += 2 if restricted else 1
        elif words[pos : pos + 2] == ["#", "["]:
            pos += 2
        elif words[pos] == "@":
            pos += 2
            while pos < len(words) and words[pos] == ".":
                pos += 2
            if pos < len(words) and words[pos] == "(":
                pos += 1
        else:
            break
    return pos


def _method(words: list[str]) -> int | None:
    """Find a member name, excluding calls within field initializers."""
    if "(" not in words:
        return None
    pos = words.index("(") - 1
    if "=" in words[:pos] or pos < 0:
        return None
    # In a generic method such as load<T extends X>(), skip type parameters.
    if words[pos] == ">":
        depth = 1
        while pos > 0 and depth:
            pos -= 1
            depth += (words[pos] == ">") - (words[pos] == "<")
        pos -= 1
    if pos >= 0 and words[pos] == "?":
        pos -= 1
    if pos < 0 or (pos and words[pos - 1] == "."):
        return None
    return pos


def _classify(
    words: list[str], language: str, member: bool
) -> tuple[str, int] | None:
    """Identify a declaration kind and its name's index in the header."""
    if not words:
        return None
    first = words[0]
    if (first == "import" and words[1:2] != ["("]) or (
        language == "rust" and first == "use"
    ):
        return "import", 0
    if first in _CONTAINERS[language]:
        return "type", 1
    if language == "go":
        if first == "import":
            return "import", 0
        if first == "func":
            if words[1:2] == ["("]:
                return "receiver", 2
            return "function", 1
    if language == "rust":
        if first == "impl":
            pos = words.index("for") + 1 if "for" in words else 1
            if words[pos : pos + 1] == ["<"] and ">" in words:
                pos = words.index(">") + 1
            while words[pos + 1 : pos + 2] == ["::"]:
                pos += 2
            return "impl", pos
        if first in {"fn", "const", "extern"} and "fn" in words[:3]:
            return "function", words.index("fn") + 1
    if language in _SCRIPT:
        if first == "function":
            return "function", 2 if words[1:2] == ["*"] else 1
        if "=" in words and ("=>" in words or "function" in words):
            if first in {"const", "let", "var"}:
                return "function", 1
            if member:
                return "function", 0
        if first in {"const", "let", "var"} and "require" in words:
            return "import", 0
    if member and language != "rust":
        method = _method(words)
        if method is not None:
            return "function", method
    return None


class _Parser:
    """Traverse each declaration body without interpreting statements."""

    def __init__(self, source: str, language: str):
        self.source = source
        self.language = language
        # A punctuation-only file can create one Python object per byte.
        self.items: list[outline_lexer.Token] = []
        for item in outline_lexer.tokens(source, language):
            if len(self.items) >= 200_000:
                raise ValueError("too many source tokens")
            self.items.append(item)
        self.pairs = _pairs(self.items)
        self.starts = [0]
        self.starts.extend(m.end() for m in re.finditer("\n", source))

    def _line_break(self, header: list[int], index: int) -> bool:
        """Recognize common implicit semicolons in Go and ECMAScript."""
        if self.language in {"java", "rust"}:
            return False
        previous = self.items[index - 1]
        current = self.items[index]
        if "\n" not in self.source[previous.end : current.start]:
            return False
        if current.value in {
            "{",
            "(",
            ".",
            ":",
            "=>",
            "extends",
            "implements",
            "from",
        }:
            return False
        if previous.value in {"=", "=>", ":", ",", ".", "|", "&", "<"}:
            return False
        if previous.value in _MODIFIERS:
            return False
        if self.items[header[0]].value == "@":
            words = [self.items[i].value for i in header]
            return _declaration_start(words) < len(words)
        return True

    def _statements(
        self, start: int, stop: int
    ) -> Iterator[tuple[list[int], int | None, int]]:
        """Yield top-level token indices, optional body opening, and end."""
        header: list[int] = []
        index = start
        while index < stop:
            value = self.items[index].value
            if header and self._line_break(header, index):
                yield header, None, index
                header = []
            if value == ";":
                if header:
                    yield header, None, index + 1
                header = []
            elif value == "{" and header:
                first = self.items[header[0]].value
                previous = self.items[header[-1]].value
                # Import lists and return types are not executable bodies.
                expression = (
                    self.language in _SCRIPT
                    and previous != "=>"
                    and any(self.items[i].value == "=>" for i in header)
                )
                if (
                    first in {"import", "use"}
                    or previous in {":", "::", "<", "const", "let", "var"}
                    or expression
                ):
                    header.append(index)
                else:
                    end = self.pairs[index] + 1
                    if end < stop and self.items[end].value == ";":
                        end += 1
                    yield header, index, end
                    header = []
                    index = end
                    continue
            else:
                header.append(index)
            index = self.pairs.get(index, index) + 1
        if header:
            yield header, None, stop

    def _signature(self, start: int, stop: int, pos: int, name: str) -> str:
        """Preserve native punctuation and omit intervening comments."""
        chunks = []
        for index in range(start, stop):
            item = self.items[index]
            if index != start and self.items[index - 1].end < item.start:
                chunks.append(" ")
            if index == pos and name:
                chunks.append(name)
            else:
                chunks.append(self.source[item.start : item.end])
        return " ".join("".join(chunks).split())

    def _owner(self, index: int) -> str:
        """Find the Go receiver type, ignoring pointer and generic syntax."""
        words = []
        for pos in range(index + 1, self.pairs[index]):
            word = self.items[pos].value
            if word == "[":
                break
            if word.isidentifier():
                words.append(word)
        return words[-1] if words else ""

    def walk(
        self, start: int, stop: int, scope: str = "", *, member: bool = False
    ) -> Iterator[Entry]:
        """Emit imports and declarations, recursing only into known blocks."""
        for header, body, end in self._statements(start, stop):
            words = [self.items[i].value for i in header]
            offset = _declaration_start(words)
            kind_index = _classify(words[offset:], self.language, member)
            if kind_index is None:
                continue
            kind, relative = kind_index
            pos = offset + relative
            if pos >= len(header):
                continue
            owner = scope
            if kind == "receiver":
                owner = self._owner(header[pos - 1])
            name = words[pos]
            if kind == "import":
                name = ""
            elif not _IDENTIFIER.fullmatch(name):
                continue
            elif owner:
                # A constructor must not make its class ambiguous by name.
                if (
                    self.language == "java"
                    and kind == "function"
                    and name == owner.rsplit(".", 1)[-1]
                    and relative == 0
                ):
                    name = "constructor"
                name = f"{owner}.{name}"
            first = self.items[header[0]].start
            last = self.items[end - 1].end
            line = bisect.bisect_right(self.starts, first)
            line_start = self.starts[line - 1]
            previous_end = self.items[header[0] - 1].end if header[0] else 0
            if (
                previous_end <= line_start
                and not self.source[line_start:first].strip()
            ):
                first = line_start
            cutoff = body if body is not None else end
            if self.items[cutoff - 1].value == ";":
                cutoff -= 1
            if kind == "function" and "=>" in words:
                cutoff = header[words.index("=>")] + 1
            selectable = "" if kind == "impl" else name
            summary = self._signature(
                header[0], cutoff, header[pos], selectable
            )
            yield Entry(
                selectable,
                line,
                bisect.bisect_left(self.starts, last),
                summary,
                first,
                last,
            )
            if body is not None and name:
                yield from self.walk(
                    body + 1,
                    self.pairs[body],
                    name,
                    member=kind in {"type", "impl"},
                )


def entries(source: str, language: str) -> Iterator[Entry]:
    """Build a source-ordered index from sanitized text with LF endings.

    Args:
        source: Masked UTF-8 source with normalized physical lines.
        language: Canonical language name.

    Yields:
        Declarations and imports with inclusive source line ranges.

    Raises:
        ValueError: Unbalanced delimiters prevent safe block extraction.
    """
    parser = _Parser(source, language)
    yield from parser.walk(0, len(parser.items))
