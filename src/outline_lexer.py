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

"""Small, non-executing lexer for source files with C-style block delimiters."""

from __future__ import annotations

import collections
import re
from typing import TYPE_CHECKING, NamedTuple

from src import delta_redaction

if TYPE_CHECKING:
    from collections.abc import Iterator

_LEXEME = re.compile(
    r"\s+|//[^\r\n]*|/\*|=>|:=|->|::|[\w$]+|.",
    re.DOTALL,
)
_RUST_RAW = re.compile(r'b?r(#{0,255})"')
_LIFETIME = re.compile(r"'\w+\b(?!')")
_COMMENT = re.compile(r"/\*|\*/")
_JS_REGEX = re.compile(r"/(?:[^/\\[\r\n]|\\.|\[(?:[^\]\\\r\n]|\\.)*\])+/[a-z]*")
_REGEX_AFTER = {"", "=", "(", "[", ",", ":", "=>", "return", "throw", "!"}
_CAMEL_CASE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_LINE_ENDING = re.compile(r"\r\n?|\n")


class Token(NamedTuple):
    """A lexical token with offsets into the input text.

    Attributes:
        value: Code spelling or an empty string for opaque literal contents.
        start: Inclusive character offset.
        end: Exclusive character offset.
    """

    value: str
    start: int
    end: int


def _comment_end(source: str, offset: int, nested: bool) -> int:
    """Consume block comments, including Rust's nested comments."""
    depth = 1
    for marker in _COMMENT.finditer(source, offset):
        if marker[0] == "*/":
            depth -= 1
            if not depth:
                return marker.end()
        elif nested:
            depth += 1
    return len(source)


def _literal_end(source: str, offset: int, delimiter: str, *, raw: bool) -> int:
    """Ignore escaped delimiters and consume unfinished literals to EOF."""
    if raw:
        end = source.find(delimiter, offset)
        return len(source) if end < 0 else end + len(delimiter)
    while offset < len(source):
        if source.startswith(delimiter, offset):
            return offset + len(delimiter)
        offset += 2 if source[offset] == "\\" else 1
    return len(source)


def _template_end(source: str, offset: int) -> int:
    """Consume nested JS templates, including quoted interpolation bodies."""
    stack = ["`"]
    while offset < len(source):
        value = source[offset]
        offset += 1
        if value == "\\":
            offset += 1
        elif value == stack[-1]:
            stack.pop()
            if not stack:
                return offset
        elif stack[-1] == "`":
            if value == "$" and source.startswith("{", offset):
                stack.append("}")
                offset += 1
        elif value == "`":
            stack.append("`")
        elif value == "{":
            stack.append("}")
        elif value in {"'", '"'}:
            offset = _literal_end(source, offset, value, raw=False)
        elif value == "/" and source.startswith("*", offset):
            offset = _comment_end(source, offset + 1, nested=False)
        elif value == "/" and source.startswith("/", offset):
            newline = source.find("\n", offset + 1)
            offset = len(source) if newline == -1 else newline
    return len(source)


def tokens(source: str, language: str) -> Iterator[Token]:
    """Scan comments and literals without interpreting their contents.

    Args:
        source: Source text in its original encoding of line endings.
        language: Canonical language name used to select lexical conventions.

    Yields:
        Code and opaque literal tokens, skipping whitespace and comments.
    """
    offset = 0
    previous = ""
    scripting = language in {"javascript", "typescript"}
    while offset < len(source):
        start = offset
        match = _LEXEME.match(source, start)
        assert match is not None
        value = match[0]
        offset = match.end()
        if value.isspace() or value.startswith("//"):
            continue
        if value == "/*":
            offset = _comment_end(source, offset, language == "rust")
            continue
        if language == "rust" and (raw := _RUST_RAW.match(source, start)):
            offset = _literal_end(source, raw.end(), '"' + raw[1], raw=True)
            value = ""
        elif language == "rust" and (life := _LIFETIME.match(source, start)):
            value, offset = life[0], life.end()
        elif (
            scripting
            and value == "'"
            and source[start - 1 : start].isalpha()
            and source[offset : offset + 1].isalpha()
            and previous not in _REGEX_AFTER
            and previous not in {"case", "from", "import", "yield", "typeof"}
        ):
            # Within a JSX word, an apostrophe is text, not a string opener.
            continue
        elif scripting and value == "`":
            offset = _template_end(source, offset)
            value = ""
        elif value in {"'", '"', "`"}:
            if language == "java" and source.startswith('"""', start):
                value = '"""'
                offset = start + 3
            offset = _literal_end(
                source, offset, value, raw=language == "go" and value == "`"
            )
            value = ""
        elif scripting and value == "/" and previous in _REGEX_AFTER:
            if pattern := _JS_REGEX.match(source, start):
                value, offset = "", pattern.end()
        yield Token(value, start, offset)
        previous = value or "literal"


def mask_bindings(source: str, language: str) -> str:
    """Mask literal values in typed assignments, templates and Go bindings.

    Args:
        source: Whole original source, before generic credential masking.
        language: Canonical language name.

    Returns:
        Source with recognized string values removed, preserving line endings.
        The caller must also apply the general capture sanitizer.
    """
    parts = []
    cursor = 0
    binding: collections.deque[str] = collections.deque(maxlen=16)
    for token in tokens(source, language):
        if token.value in {
            ";",
            "{",
            "}",
            "(",
            ")",
            ",",
            "const",
            "var",
            "let",
            "return",
        }:
            binding.clear()
        elif token.value:
            binding.append(_CAMEL_CASE.sub("_", token.value))
        elif (
            binding
            and binding[-1] in {"=", ":=", ":", "+"}
            and any(delta_redaction.is_sensitive_name(key) for key in binding)
        ):
            parts.append(source[cursor : token.start])
            parts.append('"***"')
            parts.extend(_LINE_ENDING.findall(source[token.start : token.end]))
            cursor = token.end
        else:
            binding.clear()
            # A quoted object key can introduce the next assignment.
            if token.end - token.start <= 130:
                key = source[token.start + 1 : token.end - 1]
                binding.append(_CAMEL_CASE.sub("_", key))
    parts.append(source[cursor:])
    return "".join(parts)
